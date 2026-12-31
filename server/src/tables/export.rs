//! Streaming CSV, Arrow IPC, and OOXML/Zip64 XLSX export for Arrow tables.

use std::fmt::Write as _;

use arrow_array::{Array, RecordBatch, UInt32Array};
use arrow_cast::display::FormatOptions;
use arrow_ipc::writer::StreamWriter;
use arrow_schema::ArrowError;
use arrow_select::take::take;

use super::predicates::ColumnReader;
use super::{
    ARROW_MORSEL_ROWS, CSV_TARGET_BYTES, Table, TableFilter, XLSX_MAX_COLS, XLSX_MAX_ROWS,
    XLSX_MAX_TEXT, XLSX_TARGET_BYTES,
};

/// A stable view for a download. The batch and row indices share immutable
/// Arrow buffers with the table; only the current output chunk is encoded.
pub struct TableExport {
    pub(super) batch: RecordBatch,
    pub(super) indices: Option<UInt32Array>,
    pub(super) encoder: ExportEncoder,
    pub(super) csv_header: bool,
    pub(super) offset: usize,
    pub(super) rows: usize,
    pub(super) finished: bool,
}

pub(super) enum ExportEncoder {
    Csv,
    Arrow(StreamWriter<Vec<u8>>),
    Xlsx(XlsxWriter),
}

impl TableExport {
    pub fn rows(&self) -> usize {
        self.rows
    }

    pub fn morsels(&self) -> usize {
        self.rows.div_ceil(ARROW_MORSEL_ROWS)
    }

    pub fn finished(&self) -> bool {
        self.finished
    }

    pub fn next_chunk(&mut self) -> Result<Vec<u8>, ArrowError> {
        if self.finished {
            return Ok(Vec::new());
        }
        if let ExportEncoder::Xlsx(writer) = &mut self.encoder {
            let (bytes, done) = writer.chunk(
                &self.batch,
                self.indices.as_ref(),
                self.rows,
                &mut self.offset,
            );
            self.finished = done;
            return Ok(bytes);
        }
        let bytes = if let ExportEncoder::Arrow(writer) = &mut self.encoder {
            let len = (self.rows - self.offset).min(ARROW_MORSEL_ROWS);
            if len > 0 {
                let morsel = if let Some(indices) = &self.indices {
                    let slice = indices.slice(self.offset, len);
                    let cols = self
                        .batch
                        .columns()
                        .iter()
                        .map(|column| take(column, &slice, None))
                        .collect::<Result<Vec<_>, _>>()?;
                    RecordBatch::try_new(self.batch.schema(), cols)?
                } else {
                    self.batch.slice(self.offset, len)
                };
                writer.write(&morsel)?;
                self.offset += len;
            }
            if self.offset == self.rows {
                writer.finish()?;
            }
            // Keep the IPC writer (including dictionary state) across batches;
            // remove just the bytes that are now ready for the HTTP client.
            std::mem::take(writer.get_mut())
        } else {
            self.csv_chunk()
        };
        self.finished = self.offset == self.rows;
        Ok(bytes)
    }

    /// Attach the next Arrow lot to one continuous CSV or workbook. The
    /// previous lot has left the HTTP body before the worker gets a credit.
    pub fn remote_part(
        table: Table,
        previous: Option<Self>,
        xlsx: bool,
        total: usize,
        last: bool,
    ) -> Result<Self, ArrowError> {
        let mut view = table.export_view(None, &TableFilter::default())?;
        view.csv_header = previous.is_none();
        if xlsx {
            let mismatch = || ArrowError::InvalidArgumentError("Inconsistent XLSX stream".into());
            let mut writer = if let Some(previous) = previous {
                let ExportEncoder::Xlsx(mut writer) = previous.encoder else {
                    return Err(mismatch());
                };
                if !previous.finished
                    || previous.batch.schema() != view.batch.schema()
                    || writer.total != total
                {
                    return Err(mismatch());
                }
                writer.start += previous.rows;
                // A later IPC batch has the same schema, not necessarily
                // representable values. Never finish a silently corrupt ZIP.
                XlsxWriter::validate_columns(&view, writer.start)?;
                writer
            } else {
                XlsxWriter::new(&view)?
            };
            let end = writer.start + view.rows;
            if total >= XLSX_MAX_ROWS || end > total || last != (end == total) {
                return Err(mismatch());
            }
            writer.total = total;
            view.encoder = ExportEncoder::Xlsx(writer);
        }
        Ok(view)
    }

    fn csv_chunk(&mut self) -> Vec<u8> {
        let mut out = Vec::new();
        if self.offset == 0 && self.csv_header {
            for (c, field) in self.batch.schema().fields().iter().enumerate() {
                if c > 0 {
                    out.push(b',');
                }
                write_csv_field(&mut out, field.name());
            }
            out.extend_from_slice(b"\r\n");
        }
        let options = FormatOptions::default().with_display_error(true);
        let readers: Vec<_> = self
            .batch
            .columns()
            .iter()
            .enumerate()
            .map(|(i, c)| {
                (
                    ColumnReader::from_field(c, &options, self.batch.schema_ref().field(i)),
                    c.logical_nulls(),
                )
            })
            .collect();
        let single_col = readers.len() == 1;
        let mut cell = String::with_capacity(64);
        while self.offset < self.rows {
            let row = self
                .indices
                .as_ref()
                .map_or(self.offset, |idx| idx.value(self.offset) as usize);
            for (c, (reader, nulls)) in readers.iter().enumerate() {
                if c > 0 {
                    out.push(b',');
                }
                if !nulls.as_ref().is_some_and(|nb| nb.is_null(row)) {
                    cell.clear();
                    reader.write_text(row, &mut cell);
                    if single_col && cell.is_empty() {
                        out.extend_from_slice(b"\"\"");
                    } else {
                        write_csv_field(&mut out, &cell);
                    }
                } else if single_col {
                    out.extend_from_slice(b"\"\"");
                }
            }
            out.extend_from_slice(b"\r\n");
            self.offset += 1;
            // Keep RFC 4180 records intact, even if a single one exceeds the target.
            if out.len() >= CSV_TARGET_BYTES {
                break;
            }
        }
        out
    }

    #[cfg(test)]
    pub(super) fn collect_bytes(mut self) -> Result<Vec<u8>, ArrowError> {
        let mut result = Vec::new();
        while !self.finished() {
            result.extend(self.next_chunk()?);
        }
        Ok(result)
    }
}


pub(super) fn write_csv_field(out: &mut Vec<u8>, s: &str) {
    let needs_quote = s.bytes().any(|b| matches!(b, b',' | b'"' | b'\n' | b'\r'));
    if !needs_quote {
        out.extend_from_slice(s.as_bytes());
        return;
    }
    out.push(b'"');
    for b in s.bytes() {
        if b == b'"' {
            out.extend_from_slice(b"\"\"");
        } else {
            out.push(b);
        }
    }
    out.push(b'"');
}

// A sheet is written in column-sized steps, not row-sized steps: a legal
// 16,384-column row can itself be much larger than the HTTP chunk budget.
enum SheetPart {
    Widths,
    Header,
    Data,
}

pub(super) struct XlsxWriter {
    archive: WorksheetZip,
    // Sheet coordinates span Arrow lots; the input offset is lot-local.
    start: usize,
    total: usize,
    columns: Vec<(String, usize)>,
    part: SheetPart,
    col: usize,
}

// Measure formatted Arrow values without building an unbounded string when a
// nested value would exceed Excel's cell limit. Excel counts UTF-16 code units.
#[derive(Default)]
pub(super) struct CellWidth(usize);

impl std::fmt::Write for CellWidth {
    fn write_str(&mut self, text: &str) -> std::fmt::Result {
        self.0 += text.encode_utf16().take(XLSX_MAX_TEXT + 1).count();
        if self.0 > XLSX_MAX_TEXT {
            Err(std::fmt::Error)
        } else {
            Ok(())
        }
    }
}

impl XlsxWriter {
    fn validate_columns(
        view: &TableExport,
        start: usize,
    ) -> Result<Vec<(String, usize)>, ArrowError> {
        let ncols = view.batch.num_columns();
        if view.rows >= XLSX_MAX_ROWS || ncols > XLSX_MAX_COLS {
            return Err(ArrowError::InvalidArgumentError(format!(
                "XLSX supports at most {} data rows plus a header and {} columns; got {} rows and {} columns",
                XLSX_MAX_ROWS - 1,
                XLSX_MAX_COLS,
                view.rows,
                ncols
            )));
        }
        let schema = view.batch.schema();
        let options = FormatOptions::default().with_display_error(false);
        let mut columns = Vec::with_capacity(ncols);
        let mut scratch = String::new();
        // Preflight the selected view before sending HTTP headers. Numeric and
        // fixed-size values need only a sample for width; text must fit in full.
        for (c, array) in view.batch.columns().iter().enumerate() {
            let letter = xlsx_col_name(c);
            let invalid = |row: usize| {
                ArrowError::InvalidArgumentError(format!(
                    "XLSX cannot represent cell {letter}{row} (maximum {XLSX_MAX_TEXT} UTF-16 units)"
                ))
            };
            let mut width = CellWidth::default();
            width
                .write_str(schema.field(c).name())
                .map_err(|_| invalid(1))?;
            let reader = ColumnReader::from_field(array, &options, schema.field(c));
            // Dictionaries may hide text or a formatter failure. Inspect only the
            // values referenced by the projection, not the whole backing pool.
            let mut leaf = &reader;
            while let ColumnReader::Dictionary(_, values) = leaf {
                leaf = values;
            }
            if let ColumnReader::FallbackError(error) = leaf {
                return Err(ArrowError::InvalidArgumentError(error.clone()));
            }
            let nulls = array.logical_nulls();
            let sample = view.rows.min(100);
            let limit = match leaf {
                ColumnReader::Utf8(_)
                | ColumnReader::LargeUtf8(_)
                | ColumnReader::Utf8View(_)
                | ColumnReader::FormattedText(_)
                | ColumnReader::DuckTimestamp(_, _) => view.rows,
                _ => sample,
            };
            for pos in 0..limit {
                let row = view
                    .indices
                    .as_ref()
                    .map_or(pos, |idx| idx.value(pos) as usize);
                if nulls.as_ref().is_some_and(|nb| nb.is_null(row)) {
                    continue;
                }
                let mut cell = &reader;
                let mut row = row;
                while let ColumnReader::Dictionary(keys, values) = cell {
                    row = keys
                        .integer(row)
                        .and_then(|k| usize::try_from(k).ok())
                        .ok_or_else(|| {
                            ArrowError::InvalidArgumentError("Invalid dictionary key".into())
                        })?;
                    cell = values;
                }
                let mut measured = CellWidth::default();
                let text = match cell {
                    ColumnReader::Utf8(a) => a.value(row),
                    ColumnReader::LargeUtf8(a) => a.value(row),
                    ColumnReader::Utf8View(a) => a.value(row),
                    ColumnReader::DuckTimestamp(values, _)
                        if values.value(row).unsigned_abs() == i64::MAX as u64 =>
                    {
                        return Err(ArrowError::InvalidArgumentError(format!(
                            "XLSX cannot represent cell {letter}{} (infinite DuckDB timestamp)",
                            start + pos + 2
                        )));
                    }
                    ColumnReader::FormattedText(fmt) | ColumnReader::DuckTimestamp(_, fmt) => {
                        // Never present Arrow's display error as an exported value.
                        if write!(measured, "{}", fmt.value(row)).is_err() {
                            if measured.0 > XLSX_MAX_TEXT {
                                return Err(invalid(start + pos + 2));
                            }
                            return Err(ArrowError::InvalidArgumentError(format!(
                                "XLSX cannot represent cell {letter}{} (unrepresentable value)",
                                start + pos + 2
                            )));
                        }
                        ""
                    }
                    _ => {
                        scratch.clear();
                        cell.write_text(row, &mut scratch);
                        &scratch
                    }
                };
                // A short UTF-8 string is guaranteed to fit; avoid scanning it
                // outside the width sample.
                if pos < sample || text.len() > XLSX_MAX_TEXT {
                    measured
                        .write_str(text)
                        .map_err(|_| invalid(start + pos + 2))?;
                }
                if pos < sample {
                    width.0 = width.0.max(measured.0);
                }
            }
            columns.push((letter, width.0.clamp(8, 50) + 3));
        }
        Ok(columns)
    }

    pub(super) fn new(view: &TableExport) -> Result<Self, ArrowError> {
        let columns = Self::validate_columns(view, 0)?;
        let ncols = columns.len();
        Ok(Self {
            archive: WorksheetZip::new(),
            start: 0,
            total: view.rows,
            columns,
            part: if ncols == 0 {
                SheetPart::Data
            } else {
                SheetPart::Widths
            },
            col: 0,
        })
    }

    fn chunk(
        &mut self,
        batch: &RecordBatch,
        indices: Option<&UInt32Array>,
        rows: usize,
        offset: &mut usize,
    ) -> (Vec<u8>, bool) {
        let mut sheet = String::with_capacity(XLSX_TARGET_BYTES);
        let schema = batch.schema();
        let ncols = self.columns.len();
        if self.archive.size == 0 {
            sheet.push_str(concat!(
                r#"<?xml version="1.0" encoding="UTF-8" standalone="yes"?>"#,
                r#"<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">"#,
            ));
            if let Some((last, _)) = self.columns.last() {
                let _ = write!(sheet, r#"<dimension ref="A1:{last}{}"/>"#, self.total + 1);
            }
            sheet.push_str(concat!(
                r#"<sheetViews><sheetView tabSelected="1" workbookViewId="0">"#,
                r#"<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>"#,
                "</sheetView></sheetViews>",
            ));
            sheet.push_str(if ncols == 0 { "<sheetData>" } else { "<cols>" });
        }
        let options = FormatOptions::default().with_display_error(false);
        let readers: Vec<_> = batch
            .columns()
            .iter()
            .enumerate()
            .map(|(i, column)| {
                (
                    ColumnReader::from_field(column, &options, batch.schema_ref().field(i)),
                    column.logical_nulls(),
                )
            })
            .collect();
        let mut cell = String::with_capacity(64);
        while sheet.len() < XLSX_TARGET_BYTES {
            let c = self.col;
            match self.part {
                SheetPart::Widths => {
                    let col = c + 1;
                    let width = self.columns[c].1;
                    let _ = write!(
                        sheet,
                        r#"<col min="{col}" max="{col}" width="{width}" customWidth="1"/>"#
                    );
                    self.col += 1;
                    if self.col == ncols {
                        self.col = 0;
                        self.part = SheetPart::Header;
                        sheet.push_str(r#"</cols><sheetData><row r="1">"#);
                    }
                }
                SheetPart::Header => {
                    let letter = &self.columns[c].0;
                    let _ = write!(sheet, r#"<c r="{letter}1" s="1" t="inlineStr"><is>"#);
                    write_xml_text_elem(&mut sheet, schema.field(c).name());
                    sheet.push_str("</is></c>");
                    self.col += 1;
                    if self.col == ncols {
                        sheet.push_str("</row>");
                        self.col = 0;
                        self.part = SheetPart::Data;
                    }
                }
                SheetPart::Data => {
                    if *offset == rows {
                        break;
                    }
                    let excel_row = self.start + *offset + 2;
                    if c == 0 {
                        let _ = write!(sheet, r#"<row r="{excel_row}">"#);
                    }
                    if let Some((reader, nulls)) = readers.get(c) {
                        let row = indices.map_or(*offset, |idx| idx.value(*offset) as usize);
                        if !nulls.as_ref().is_some_and(|nb| nb.is_null(row)) {
                            reader.write_xlsx_cell(
                                row,
                                &self.columns[c].0,
                                excel_row,
                                &mut cell,
                                &mut sheet,
                            );
                        }
                        self.col += 1;
                    }
                    if self.col == ncols {
                        sheet.push_str("</row>");
                        self.col = 0;
                        *offset += 1;
                    }
                }
            }
        }
        let done = matches!(self.part, SheetPart::Data) && *offset == rows;
        let last = done && self.start + rows == self.total;
        if last {
            sheet.push_str("</sheetData></worksheet>");
        }
        (self.archive.emit(sheet.into_bytes(), last), done)
    }
}

pub(super) fn xlsx_col_name(mut idx: usize) -> String {
    let mut chars = Vec::with_capacity(3);
    loop {
        chars.push((b'A' + (idx % 26) as u8) as char);
        if idx < 26 {
            break;
        }
        idx = idx / 26 - 1;
    }
    chars.into_iter().rev().collect()
}

pub(super) fn write_xml_text_elem(out: &mut String, s: &str) {
    let preserve = s.starts_with(char::is_whitespace)
        || s.ends_with(char::is_whitespace)
        || s.contains('\n')
        || s.contains('\t');
    if preserve {
        out.push_str(r#"<t xml:space="preserve">"#);
    } else {
        out.push_str("<t>");
    }
    for (i, ch) in s.char_indices() {
        match ch {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            // XML parsers normalise raw CRs. Preserve them and encode XML 1.0
            // controls using SpreadsheetML's escaped-character convention.
            '\r' => out.push_str("&#13;"),
            '\u{0000}'..='\u{0008}'
            | '\u{000B}'
            | '\u{000C}'
            | '\u{000E}'..='\u{001F}'
            | '\u{FFFE}'
            | '\u{FFFF}' => {
                let _ = write!(out, "_x{:04X}_", ch as u32);
            }
            '_' if s.as_bytes().get(i + 1..i + 7).is_some_and(|tail| {
                tail[0] == b'x' && tail[5] == b'_' && tail[1..5].iter().all(u8::is_ascii_hexdigit)
            }) =>
            {
                out.push_str("_x005F_")
            }
            _ => out.push(ch),
        }
    }
    out.push_str("</t>");
}

const XLSX_CONTENT_TYPES: &str = concat!(
    r#"<?xml version="1.0" encoding="UTF-8" standalone="yes"?>"#,
    r#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">"#,
    r#"<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>"#,
    r#"<Default Extension="xml" ContentType="application/xml"/>"#,
    r#"<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>"#,
    r#"<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>"#,
    r#"<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>"#,
    r#"</Types>"#,
);

const XLSX_ROOT_RELS: &str = concat!(
    r#"<?xml version="1.0" encoding="UTF-8" standalone="yes"?>"#,
    r#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">"#,
    r#"<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>"#,
    r#"</Relationships>"#,
);

const XLSX_WORKBOOK: &str = concat!(
    r#"<?xml version="1.0" encoding="UTF-8" standalone="yes"?>"#,
    r#"<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">"#,
    r#"<sheets><sheet name="Data" sheetId="1" r:id="rId1"/></sheets>"#,
    r#"</workbook>"#,
);

const XLSX_WORKBOOK_RELS: &str = concat!(
    r#"<?xml version="1.0" encoding="UTF-8" standalone="yes"?>"#,
    r#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">"#,
    r#"<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>"#,
    r#"<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>"#,
    r#"</Relationships>"#,
);

const XLSX_STYLES: &str = concat!(
    r#"<?xml version="1.0" encoding="UTF-8" standalone="yes"?>"#,
    r#"<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">"#,
    r#"<fonts count="2">"#,
    r#"<font><sz val="11"/><name val="Calibri"/></font>"#,
    r#"<font><b/><sz val="11"/><name val="Calibri"/></font>"#,
    r#"</fonts>"#,
    r#"<fills count="3">"#,
    r#"<fill><patternFill patternType="none"/></fill>"#,
    r#"<fill><patternFill patternType="gray125"/></fill>"#,
    r#"<fill><patternFill patternType="solid"><fgColor rgb="FFF2F2F2"/><bgColor indexed="64"/></patternFill></fill>"#,
    r#"</fills>"#,
    r#"<borders count="2">"#,
    r#"<border><left/><right/><top/><bottom/><diagonal/></border>"#,
    r#"<border><left/><right/><top/><bottom style="thin"><color rgb="FFD9D9D9"/></bottom><diagonal/></border>"#,
    r#"</borders>"#,
    r#"<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>"#,
    r#"<cellXfs count="2">"#,
    r#"<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>"#,
    r#"<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>"#,
    r#"</cellXfs>"#,
    r#"<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>"#,
    r#"</styleSheet>"#,
);

const CRC32_TABLE: [u32; 256] = {
    let mut table = [0u32; 256];
    let mut i = 0usize;
    while i < 256 {
        let mut c = i as u32;
        let mut k = 0;
        while k < 8 {
            c = if c & 1 != 0 {
                0xEDB8_8320 ^ (c >> 1)
            } else {
                c >> 1
            };
            k += 1;
        }
        table[i] = c;
        i += 1;
    }
    table
};

pub(super) fn crc32_update(previous: u32, data: &[u8]) -> u32 {
    let mut crc = !previous;
    for &b in data {
        crc = CRC32_TABLE[((crc ^ u32::from(b)) & 0xFF) as usize] ^ (crc >> 8);
    }
    !crc
}

const XLSX_PARTS: [(&str, &str); 5] = [
    ("[Content_Types].xml", XLSX_CONTENT_TYPES),
    ("_rels/.rels", XLSX_ROOT_RELS),
    ("xl/workbook.xml", XLSX_WORKBOOK),
    ("xl/_rels/workbook.xml.rels", XLSX_WORKBOOK_RELS),
    ("xl/styles.xml", XLSX_STYLES),
];
const XLSX_SHEET: &str = "xl/worksheets/sheet1.xml";

struct ZipEntry {
    name: &'static str,
    crc: u32,
    size: u64,
    offset: u32,
}

impl ZipEntry {
    // All parts are STORED (no compression). Only the final sheet has an
    // unknown length: flag 3, ZIP64 sizes and a descriptor after the payload.
    fn header(&self, out: &mut Vec<u8>, central: bool) {
        let streamed = self.name == XLSX_SHEET;
        let version: u16 = if streamed { 45 } else { 20 };
        let flags: u16 = if streamed { 8 } else { 0 };
        let size = if streamed {
            u32::MAX
        } else {
            u32::try_from(self.size).expect("static OOXML part")
        };
        let extra: u16 = if streamed { 20 } else { 0 };
        if central {
            out.extend_from_slice(b"PK\x01\x02");
            out.extend_from_slice(&version.to_le_bytes()); // made by
        } else {
            out.extend_from_slice(b"PK\x03\x04");
        }
        out.extend_from_slice(&version.to_le_bytes());
        out.extend_from_slice(&flags.to_le_bytes());
        out.extend_from_slice(&[0, 0, 0, 0, 0x21, 0]); // STORED, time 00:00, date 1980-01-01
        out.extend_from_slice(&self.crc.to_le_bytes());
        out.extend_from_slice(&size.to_le_bytes());
        out.extend_from_slice(&size.to_le_bytes());
        out.extend_from_slice(&(self.name.len() as u16).to_le_bytes());
        out.extend_from_slice(&extra.to_le_bytes());
        if central {
            out.extend_from_slice(&[0; 10]); // no comment, single disk, no attributes
            out.extend_from_slice(&self.offset.to_le_bytes());
        }
        out.extend_from_slice(self.name.as_bytes());
        if streamed {
            out.extend_from_slice(&[1, 0, 16, 0]); // ZIP64 extended information
            out.extend_from_slice(&self.size.to_le_bytes());
            out.extend_from_slice(&self.size.to_le_bytes());
        }
    }
}

/// The only retained ZIP data is a small directory for the six fixed parts.
/// Sheet bytes are consumed once; size and CRC survive successive body polls.
pub(super) struct WorksheetZip {
    pub(super) directory: Vec<u8>,
    pub(super) data_offset: u64,
    sheet_offset: u32,
    crc: u32,
    pub(super) size: u64,
}

impl WorksheetZip {
    pub(super) fn new() -> Self {
        Self {
            directory: Vec::new(),
            data_offset: 0,
            sheet_offset: 0,
            crc: 0,
            size: 0,
        }
    }

    pub(super) fn emit(&mut self, data: Vec<u8>, last: bool) -> Vec<u8> {
        let mut out = if self.size == 0 {
            let mut head = Vec::with_capacity(data.len() + 8192);
            for (name, body) in XLSX_PARTS {
                let entry = ZipEntry {
                    name,
                    crc: crc32_update(0, body.as_bytes()),
                    size: body.len() as u64,
                    offset: u32::try_from(head.len()).expect("static OOXML prefix"),
                };
                entry.header(&mut head, false);
                head.extend_from_slice(body.as_bytes());
                entry.header(&mut self.directory, true);
            }
            self.sheet_offset = u32::try_from(head.len()).expect("static OOXML prefix");
            ZipEntry {
                name: XLSX_SHEET,
                offset: self.sheet_offset,
                size: 0,
                crc: 0,
            }
            .header(&mut head, false);
            self.data_offset = head.len() as u64;
            head
        } else {
            Vec::new()
        };
        self.crc = crc32_update(self.crc, &data);
        self.size += data.len() as u64;
        if out.is_empty() {
            out = data;
        } else {
            out.extend_from_slice(&data);
        }
        if last {
            self.finish(&mut out);
        }
        out
    }

    pub(super) fn finish(&mut self, out: &mut Vec<u8>) {
        out.extend_from_slice(b"PK\x07\x08");
        out.extend_from_slice(&self.crc.to_le_bytes());
        out.extend_from_slice(&self.size.to_le_bytes());
        out.extend_from_slice(&self.size.to_le_bytes());
        let cd_offset = self.data_offset + self.size + 24; // includes ZIP64 descriptor
        ZipEntry {
            name: XLSX_SHEET,
            offset: self.sheet_offset,
            size: self.size,
            crc: self.crc,
        }
        .header(&mut self.directory, true);
        let cd_size = u32::try_from(self.directory.len()).expect("six fixed ZIP entries");
        out.extend_from_slice(&self.directory);
        let count = XLSX_PARTS.len() as u16 + 1;
        if cd_offset >= u64::from(u32::MAX) {
            // ZIP64 EOCD and locator. Neither entry count nor directory size
            // can overflow here, but the sheet can push its offset past 4 GiB.
            out.extend_from_slice(b"PK\x06\x06");
            out.extend_from_slice(&44u64.to_le_bytes());
            out.extend_from_slice(&[45, 0, 45, 0]);
            out.extend_from_slice(&[0; 8]);
            out.extend_from_slice(&u64::from(count).to_le_bytes());
            out.extend_from_slice(&u64::from(count).to_le_bytes());
            out.extend_from_slice(&u64::from(cd_size).to_le_bytes());
            out.extend_from_slice(&cd_offset.to_le_bytes());
            out.extend_from_slice(b"PK\x06\x07");
            out.extend_from_slice(&0u32.to_le_bytes());
            out.extend_from_slice(&(cd_offset + u64::from(cd_size)).to_le_bytes());
            out.extend_from_slice(&1u32.to_le_bytes());
        }
        out.extend_from_slice(b"PK\x05\x06");
        out.extend_from_slice(&[0; 4]);
        out.extend_from_slice(&count.to_le_bytes());
        out.extend_from_slice(&count.to_le_bytes());
        out.extend_from_slice(&cd_size.to_le_bytes());
        out.extend_from_slice(&u32::try_from(cd_offset).unwrap_or(u32::MAX).to_le_bytes());
        out.extend_from_slice(&0u16.to_le_bytes());
    }
}

