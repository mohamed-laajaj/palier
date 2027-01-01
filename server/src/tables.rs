//! Arrow tables kept in memory: paged, filtered, sorted, and exported directly from Arrow.

use std::cmp::Ordering;
use std::collections::{HashMap, VecDeque};
use std::fmt::Write as _;
use std::io::{Cursor, Write as _};
use std::sync::{Arc, Mutex};

use arrow_array::cast::AsArray;
use arrow_array::{
    Array, ArrayRef, BooleanArray, Date32Array, Float32Array, Float64Array, Int8Array, Int16Array,
    Int32Array, Int64Array, LargeStringArray, RecordBatch, StringArray, StringViewArray,
    TimestampNanosecondArray, UInt8Array, UInt16Array, UInt32Array, UInt64Array,
};
use arrow_cast::display::{ArrayFormatter, FormatOptions};
use arrow_ipc::reader::StreamReader;
use arrow_ipc::writer::StreamWriter;
use arrow_ord::sort::{SortOptions, sort_to_indices};
use arrow_schema::{ArrowError, DataType};
use arrow_select::concat::concat_batches;
use arrow_select::take::{take, take_record_batch};
use flate2::Compression;
use flate2::write::DeflateEncoder;
use serde::{Deserialize, Serialize};
use serde_json::{Number, Value};

pub const MAX_PAGE: usize = 500;
pub const ARROW_MORSEL_ROWS: usize = 65_536;
const INLINE_MAX_ROWS: usize = 200;
const INLINE_MAX_BYTES: usize = 65_536; // 64 KiB cap so large tables stay lazy-paged over HTTP

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
pub struct Order {
    pub column: usize,
    #[serde(default)]
    pub descending: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct TableFilter {
    pub query: Option<String>,
    pub column_filters: Vec<(usize, String)>,
}

impl TableFilter {
    pub fn predicates(&self) -> impl Iterator<Item = (usize, &str, &str)> {
        self.column_filters.iter().map(|(i, raw)| {
            let (op, value) = split_predicate(raw);
            (*i, op, value)
        })
    }

    fn is_empty(&self) -> bool {
        let has_q = self
            .query
            .as_deref()
            .map(str::trim)
            .is_some_and(|s| !s.is_empty());
        let has_col = self
            .column_filters
            .iter()
            .any(|(_, v)| !v.trim().is_empty());
        !has_q && !has_col
    }
}

#[derive(Debug, Serialize, PartialEq)]
pub struct Page {
    pub offset: usize,
    pub total: usize,
    pub unfiltered_total: usize,
    pub rows: Vec<Vec<Value>>,
    pub indices: Vec<usize>,
}

const MAX_CACHED_VIEWS: usize = 4;
const MAX_VIEW_BYTES: usize = 16 << 20;
const CSV_TARGET_BYTES: usize = 128 << 10;
const XLSX_TARGET_BYTES: usize = 128 << 10;
const XLSX_MAX_ROWS: usize = 1_048_576;
const XLSX_MAX_COLS: usize = 16_384;
const XLSX_MAX_TEXT: usize = 32_767;

/// An index is valid only for this exact immutable table, ordering and filter.
/// The table owns the LRU, so replacing its content can never reuse stale rows.
struct CachedView {
    order: Option<Order>,
    filter: TableFilter,
    indices: UInt32Array,
    bytes: usize,
}

#[derive(Default)]
struct ViewCache {
    entries: VecDeque<CachedView>,
    bytes: usize,
}

impl ViewCache {
    fn get(&mut self, order: Option<Order>, filter: &TableFilter) -> Option<UInt32Array> {
        let pos = self
            .entries
            .iter()
            .position(|v| v.order == order && v.filter == *filter)?;
        let hit = self.entries.remove(pos)?;
        let result = hit.indices.clone();
        self.entries.push_front(hit);
        Some(result)
    }

    fn insert(&mut self, order: Option<Order>, filter: &TableFilter, indices: &UInt32Array) {
        let bytes = indices.get_array_memory_size()
            + filter.query.as_ref().map_or(0, String::len)
            + filter
                .column_filters
                .iter()
                .map(|(_, v)| size_of::<(usize, String)>() + v.len())
                .sum::<usize>();
        if bytes > MAX_VIEW_BYTES || self.get(order, filter).is_some() {
            return;
        }
        while self.entries.len() >= MAX_CACHED_VIEWS || self.bytes + bytes > MAX_VIEW_BYTES {
            let Some(victim) = self.entries.pop_back() else {
                break;
            };
            self.bytes -= victim.bytes;
        }
        self.entries.push_front(CachedView {
            order,
            filter: filter.clone(),
            indices: indices.clone(),
            bytes,
        });
        self.bytes += bytes;
    }
}

fn record_alloc(allocs: &mut HashMap<usize, usize>, ptr: usize, bytes: usize) {
    if bytes > 0 {
        allocs
            .entry(ptr)
            .and_modify(|prev| *prev = (*prev).max(bytes))
            .or_insert(bytes);
    }
}

/// Separate deduplicated physical Arrow buffer allocations from logical slice bytes.
///
/// Single-batch IPC streams share one backing allocation across columns, so summing
/// `Array::get_array_memory_size()` multiplies that capacity by the column count.
/// Deduplicating by each Arrow buffer's base `data_ptr()` counts every shared allocation
/// once while still covering dictionaries, null bitmaps, variadic views and child arrays.
fn inspect_batch_memory(batch: &RecordBatch) -> (Vec<(usize, usize)>, usize) {
    let mut allocs: HashMap<usize, usize> = HashMap::new();
    let mut logical = 0usize;
    let mut stack = Vec::with_capacity(batch.num_columns());
    for col in batch.columns() {
        let data = col.to_data();
        let slice_size = data.get_slice_memory_size().ok();
        if let Some(size) = slice_size {
            logical = logical.saturating_add(size);
        }
        stack.push((data, slice_size.is_some()));
    }
    while let Some((data, adjust_variadic)) = stack.pop() {
        if adjust_variadic && matches!(data.data_type(), DataType::Utf8View | DataType::BinaryView)
        {
            // `ArrayData::get_slice_memory_size()` adds `buffer.capacity()` for variadic
            // data buffers; replace excess shared IPC capacity with each buffer's slice len.
            for buffer in data.buffers().iter().skip(1) {
                let excess = buffer.capacity().saturating_sub(buffer.len());
                logical = logical.saturating_sub(excess);
            }
        } else if !adjust_variadic {
            logical = logical
                .saturating_add(data.buffers().iter().map(|b| b.len()).sum::<usize>())
                .saturating_add(data.nulls().map_or(0, |n| n.buffer().len()));
        }
        for buffer in data.buffers() {
            let retained = buffer.capacity().max(buffer.len());
            record_alloc(&mut allocs, buffer.data_ptr().as_ptr() as usize, retained);
        }
        if let Some(nulls) = data.nulls() {
            let buffer = nulls.buffer();
            let retained = buffer.capacity().max(buffer.len());
            record_alloc(&mut allocs, buffer.data_ptr().as_ptr() as usize, retained);
        }
        stack.extend(
            data.child_data()
                .iter()
                .cloned()
                .map(|child| (child, adjust_variadic)),
        );
    }
    (allocs.into_iter().collect(), logical)
}

pub struct Table {
    batch: RecordBatch,
    batch_allocs: Vec<(usize, usize)>,
    logical_bytes: usize,
    views: Mutex<ViewCache>,
    // Keep at most one previously published parent. It is not a routable
    // table reference: only the current projection is in the session map.
    pub(crate) parent: Option<(String, Arc<Table>)>,
    /// Pre-serialized initial page (offset 0, unsorted, unfiltered) for small tables inlined into WS `set`.
    inline_page_json: Option<Arc<str>>,
}

impl Table {
    pub fn from_ipc(bytes: Vec<u8>) -> Result<Self, ArrowError> {
        let reader = StreamReader::try_new(Cursor::new(bytes), None)?;
        let schema = reader.schema();
        let batches = reader.collect::<Result<Vec<_>, _>>()?;
        let batch = if batches.len() == 1 {
            batches.into_iter().next().unwrap()
        } else {
            concat_batches(&schema, &batches)?
        };
        Ok(Self::from_batch(batch))
    }

    fn from_batch(batch: RecordBatch) -> Self {
        let (batch_allocs, logical_bytes) = inspect_batch_memory(&batch);
        let mut table = Self {
            batch,
            batch_allocs,
            logical_bytes,
            views: Mutex::new(ViewCache::default()),
            inline_page_json: None,
            parent: None,
        };
        if table.batch.num_rows() <= INLINE_MAX_ROWS
            && let Ok(first) = table.page(0, INLINE_MAX_ROWS, None)
            && let Ok(text) = serde_json::to_string(&first)
            && text.len() <= INLINE_MAX_BYTES
        {
            table.inline_page_json = Some(Arc::from(text));
        }
        table
    }

    /// Ordered, unique LE u32 positions in the original Arrow batch, not in
    /// the previous slice. Only a worker can send this frame.
    pub fn project(self: &Arc<Self>, base: String, bytes: &[u8]) -> Result<Arc<Self>, ArrowError> {
        let invalid = || ArrowError::InvalidArgumentError("invalid table projection".into());
        if self.parent.is_some()
            || !bytes.len().is_multiple_of(4)
            || bytes.len() / 4 > self.batch.num_rows()
        {
            return Err(invalid());
        }
        let mut positions = Vec::with_capacity(bytes.len() / 4);
        for raw in bytes.as_chunks::<4>().0 {
            let i = u32::from_le_bytes(*raw);
            if i as usize >= self.batch.num_rows()
                || positions.last().is_some_and(|last| *last >= i)
            {
                return Err(invalid());
            }
            positions.push(i);
        }
        let mut table = Self::from_batch(take_record_batch(
            &self.batch,
            &UInt32Array::from(positions),
        )?);
        table.parent = Some((base, Arc::clone(self)));
        Ok(Arc::new(table))
    }

    pub fn inline_page(&self) -> Option<&str> {
        self.inline_page_json.as_deref()
    }

    #[cfg(test)]
    fn approx_bytes(&self) -> usize {
        let mut allocs = HashMap::new();
        let other = self.account_memory(&mut allocs);
        allocs.values().copied().fold(other, usize::saturating_add)
    }

    /// Logical Arrow data bytes across this table's columns, nulls, dictionaries and children.
    pub fn logical_bytes(&self) -> usize {
        self.logical_bytes
    }

    /// Record this table's physical Arrow buffer allocations into `allocs` (deduplicated by base
    /// pointer across tables/parents) and return non-buffer owned bytes (inline page + cached views).
    pub(crate) fn account_memory(&self, allocs: &mut HashMap<usize, usize>) -> usize {
        for &(ptr, bytes) in &self.batch_allocs {
            record_alloc(allocs, ptr, bytes);
        }
        let inline = self.inline_page_json.as_ref().map_or(0, |s| s.len());
        inline.saturating_add(self.views.lock().unwrap_or_else(|p| p.into_inner()).bytes)
    }

    pub fn page(
        &self,
        offset: usize,
        limit: usize,
        order: Option<Order>,
    ) -> Result<Page, ArrowError> {
        self.page_filtered(offset, limit, order, &TableFilter::default())
    }

    pub fn page_filtered(
        &self,
        offset: usize,
        limit: usize,
        order: Option<Order>,
        filter: &TableFilter,
    ) -> Result<Page, ArrowError> {
        self.validate_params(order, filter)?;
        let unfiltered_total = self.batch.num_rows();
        let capped_limit = limit.min(MAX_PAGE);

        if order.is_none() && filter.is_empty() {
            let total = unfiltered_total;
            let offset = offset.min(total);
            let count = capped_limit.min(total - offset);
            let columns: Vec<ArrayRef> = self
                .batch
                .columns()
                .iter()
                .map(|c| c.slice(offset, count))
                .collect();
            let indices: Vec<usize> = (offset..offset + count).collect();
            return Ok(Page {
                offset,
                total,
                unfiltered_total,
                rows: to_rows(&columns, count, self.batch.schema_ref())?,
                indices,
            });
        }

        let all_indices = self.resolve_indices(order, filter)?;
        let total = all_indices.len();
        let offset = offset.min(total);
        let count = capped_limit.min(total - offset);
        let slice = all_indices.slice(offset, count);
        let orig_indices: Vec<usize> = (0..slice.len()).map(|i| slice.value(i) as usize).collect();
        let cols = self
            .batch
            .columns()
            .iter()
            .map(|c| take(c, &slice, None))
            .collect::<Result<Vec<_>, _>>()?;
        Ok(Page {
            offset,
            total,
            unfiltered_total,
            rows: to_rows(&cols, count, self.batch.schema_ref())?,
            indices: orig_indices,
        })
    }

    pub fn export_csv(
        &self,
        order: Option<Order>,
        filter: &TableFilter,
    ) -> Result<TableExport, ArrowError> {
        self.export_view(order, filter)
    }

    pub fn export_arrow_stream(
        &self,
        order: Option<Order>,
        filter: &TableFilter,
    ) -> Result<TableExport, ArrowError> {
        let mut view = self.export_view(order, filter)?;
        view.encoder =
            ExportEncoder::Arrow(StreamWriter::try_new(Vec::new(), &self.batch.schema())?);
        Ok(view)
    }

    #[cfg(test)]
    pub fn export_xlsx(
        &self,
        order: Option<Order>,
        filter: &TableFilter,
    ) -> Result<TableExport, ArrowError> {
        self.export_xlsx_with_options(order, filter, false)
    }

    pub fn export_xlsx_with_options(
        &self,
        order: Option<Order>,
        filter: &TableFilter,
        native_excel_types: bool,
    ) -> Result<TableExport, ArrowError> {
        let mut view = self.export_view(order, filter)?;
        view.encoder = ExportEncoder::Xlsx(XlsxWriter::new(&view, native_excel_types)?);
        Ok(view)
    }

    fn export_view(
        &self,
        order: Option<Order>,
        filter: &TableFilter,
    ) -> Result<TableExport, ArrowError> {
        self.validate_params(order, filter)?;
        let indices = if order.is_none() && filter.is_empty() {
            None
        } else {
            Some(self.resolve_indices(order, filter)?)
        };
        Ok(TableExport {
            rows: indices
                .as_ref()
                .map_or(self.batch.num_rows(), |idx| idx.len()),
            batch: self.batch.clone(),
            indices,
            encoder: ExportEncoder::Csv,
            csv_header: true,
            safe_formulas: false,
            offset: 0,
            finished: false,
        })
    }

    fn validate_params(
        &self,
        order: Option<Order>,
        filter: &TableFilter,
    ) -> Result<(), ArrowError> {
        let ncols = self.batch.num_columns();
        if let Some(ord) = order
            && ord.column >= ncols
        {
            return Err(ArrowError::InvalidArgumentError("no such column".into()));
        }
        for (col_idx, op, _) in filter.predicates() {
            if col_idx >= ncols {
                return Err(ArrowError::InvalidArgumentError("no such column".into()));
            }
            let mut dtype = self.batch.column(col_idx).data_type();
            while let DataType::Dictionary(_, values) = dtype {
                dtype = values.as_ref();
            }
            if !matches!(op, "" | "=") && !dtype.is_numeric() && !self.numeric_text(col_idx) {
                return Err(ArrowError::InvalidArgumentError(
                    "Ordering filters need a numeric column.".into(),
                ));
            }
        }
        Ok(())
    }

    fn resolve_indices(
        &self,
        order: Option<Order>,
        filter: &TableFilter,
    ) -> Result<UInt32Array, ArrowError> {
        let cache = || self.views.lock().unwrap_or_else(|p| p.into_inner());
        if let Some(indices) = cache().get(order, filter) {
            return Ok(indices);
        }
        // Never hold the cache lock while sorting or scanning an uncached view.
        let indices = self.compute_indices(order, filter)?;
        cache().insert(order, filter, &indices);
        Ok(indices)
    }

    fn numeric_text(&self, index: usize) -> bool {
        let schema = self.batch.schema();
        let field = schema.field(index);
        field.data_type() == &DataType::Utf8
            && field
                .metadata()
                .get("palier:logical")
                .is_some_and(|s| s == "numeric")
    }

    fn sort_indices(
        &self,
        ord: Order,
        rows: Option<&UInt32Array>,
    ) -> Result<UInt32Array, ArrowError> {
        let options = SortOptions {
            descending: ord.descending,
            nulls_first: false,
        };
        let subset = |col: &ArrayRef| match rows {
            Some(indices) => take(col, indices, None),
            None => Ok(Arc::clone(col)),
        };
        let column = subset(self.batch.column(ord.column))?;
        if !self.numeric_text(ord.column) {
            return sort_to_indices(&column, Some(options), None);
        }
        // PostgreSQL NUMERIC has no fixed scale in the cursor metadata. Parse
        // once and sort borrowed digits, including values wider than Decimal256.
        let values = column.as_string::<i32>();
        let decimals = values
            .iter()
            .map(|v| v.map(Decimal::postgres).transpose())
            .collect::<Result<Vec<_>, _>>()?;
        let mut order: Vec<u32> = match self
            .batch
            .schema()
            .metadata()
            .get("palier:row_key")
            .and_then(|name| self.batch.column_by_name(name))
        {
            Some(key) => sort_to_indices(&subset(key)?, Some(options), None)?
                .values()
                .to_vec(),
            None => (0..values.len() as u32).collect(),
        };
        order.sort_by(
            |&a, &b| match (&decimals[a as usize], &decimals[b as usize]) {
                (Some(x), Some(y)) => {
                    if ord.descending {
                        y.cmp(x)
                    } else {
                        x.cmp(y)
                    }
                }
                (Some(_), None) => Ordering::Less,
                (None, Some(_)) => Ordering::Greater,
                (None, None) => Ordering::Equal,
            },
        );
        Ok(UInt32Array::from(order))
    }

    fn compute_indices(
        &self,
        order: Option<Order>,
        filter: &TableFilter,
    ) -> Result<UInt32Array, ArrowError> {
        if filter.is_empty() {
            let ord = order.expect("compute_indices called with empty filter and no order");
            return self.sort_indices(ord, None);
        }

        let nrows = self.batch.num_rows();
        let options = FormatOptions::default().with_display_error(true);

        let col_preds: Vec<(usize, ColPredicate<'_>)> = filter
            .predicates()
            .filter_map(|(index, op, value)| {
                let dtype = self.batch.column(index).data_type();
                ColPredicate::parse(op, value, dtype, self.numeric_text(index)).map(|p| (index, p))
            })
            .collect();

        let query_needle = filter
            .query
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(Needle::new);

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

        let mut matching = Vec::new();
        let mut scratch = String::with_capacity(64);

        'rows: for row in 0..nrows {
            // 1. Evaluate column-specific predicates first (narrows before global scan).
            for (col_idx, pred) in &col_preds {
                let (reader, nulls) = &readers[*col_idx];
                let is_null = nulls.as_ref().is_some_and(|nb| nb.is_null(row));
                if !pred.matches(reader, is_null, row, &mut scratch) {
                    continue 'rows;
                }
            }
            // 2. Evaluate global substring query across all columns (short-circuits on first hit).
            if let Some(ref needle) = query_needle {
                let mut hit = false;
                for (reader, nulls) in &readers {
                    let is_null = nulls.as_ref().is_some_and(|nb| nb.is_null(row));
                    if !is_null && reader.contains_needle(row, needle, &mut scratch) {
                        hit = true;
                        break;
                    }
                }
                if !hit {
                    continue 'rows;
                }
            }
            matching.push(row as u32);
        }

        let filtered = UInt32Array::from(matching);
        match order {
            None => Ok(filtered),
            Some(_) if filtered.is_empty() => Ok(filtered),
            Some(ord) => {
                // Sort only the filtered subset, then map back to original row indices.
                let sub_order = self.sort_indices(ord, Some(&filtered))?;
                let mapped: Vec<u32> = (0..sub_order.len())
                    .map(|i| filtered.value(sub_order.value(i) as usize))
                    .collect();
                Ok(UInt32Array::from(mapped))
            }
        }
    }
}

/// A stable view for a download. The batch and row indices share immutable
/// Arrow buffers with the table; only the current output chunk is encoded.
pub struct TableExport {
    batch: RecordBatch,
    indices: Option<UInt32Array>,
    encoder: ExportEncoder,
    csv_header: bool,
    safe_formulas: bool,
    offset: usize,
    rows: usize,
    finished: bool,
}

enum ExportEncoder {
    Csv,
    Arrow(StreamWriter<Vec<u8>>),
    Xlsx(XlsxWriter),
}

impl TableExport {
    pub fn with_safe_formulas(mut self, safe_formulas: bool) -> Self {
        self.safe_formulas = safe_formulas;
        self
    }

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
    #[cfg(test)]
    pub fn remote_part(
        table: Table,
        previous: Option<Self>,
        xlsx: bool,
        total: usize,
        last: bool,
    ) -> Result<Self, ArrowError> {
        Self::remote_part_with_options(table, previous, xlsx, total, last, false, false)
    }

    pub fn remote_part_with_options(
        table: Table,
        previous: Option<Self>,
        xlsx: bool,
        total: usize,
        last: bool,
        safe_formulas: bool,
        native_excel_types: bool,
    ) -> Result<Self, ArrowError> {
        let mut view = table.export_view(None, &TableFilter::default())?;
        view.csv_header = previous.is_none();
        view.safe_formulas = safe_formulas;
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
                XlsxWriter::new(&view, native_excel_types)?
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
        let safe = self.safe_formulas;
        if self.offset == 0 && self.csv_header {
            for (c, field) in self.batch.schema().fields().iter().enumerate() {
                if c > 0 {
                    out.push(b',');
                }
                write_csv_field_opt(&mut out, field.name(), safe);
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
                        write_csv_field_opt(&mut out, &cell, safe);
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
    fn collect_bytes(mut self) -> Result<Vec<u8>, ArrowError> {
        let mut result = Vec::new();
        while !self.finished() {
            result.extend(self.next_chunk()?);
        }
        Ok(result)
    }
}

struct Needle {
    lower: String,
    is_ascii: bool,
}

impl Needle {
    fn new(raw: &str) -> Self {
        let lower = raw.to_lowercase();
        let is_ascii = lower.is_ascii();
        Self { lower, is_ascii }
    }

    #[inline]
    fn matches_str(&self, haystack: &str) -> bool {
        if self.lower.is_empty() {
            return true;
        }
        if self.is_ascii && haystack.is_ascii() {
            let nb = self.lower.as_bytes();
            let hb = haystack.as_bytes();
            if nb.len() > hb.len() {
                return false;
            }
            hb.windows(nb.len()).any(|w| w.eq_ignore_ascii_case(nb))
        } else {
            haystack.to_lowercase().contains(&self.lower)
        }
    }

    #[inline]
    fn eq_str(&self, haystack: &str) -> bool {
        if self.is_ascii && haystack.is_ascii() {
            haystack.eq_ignore_ascii_case(&self.lower)
        } else {
            haystack.to_lowercase() == self.lower
        }
    }
}

#[derive(Clone, Copy)]
enum CmpOp {
    Ge,
    Le,
    Gt,
    Lt,
    Eq,
}

impl CmpOp {
    fn accepts(self, order: Ordering) -> bool {
        match self {
            Self::Ge => !order.is_lt(),
            Self::Le => !order.is_gt(),
            Self::Gt => order.is_gt(),
            Self::Lt => order.is_lt(),
            Self::Eq => order.is_eq(),
        }
    }
}

/// A borrowed, exact base-10 number for Decimal32/64/128/256 and fractional
/// thresholds on integer columns. No f64 round trip, truncation or expansion
/// of exponents. E.g. -0.003400 and -34e-4 both compare as (-, -2, "34").
struct Decimal<'a> {
    sign: i8,
    point: i64,
    whole: &'a str,
    fraction: &'a str,
}

impl<'a> Decimal<'a> {
    fn postgres(value: &'a str) -> Result<Self, ArrowError> {
        let sign = match value {
            "-Infinity" => -2,
            "Infinity" => 2,
            "NaN" => 3,
            _ => {
                return Self::parse(value)
                    .ok_or_else(|| ArrowError::ParseError("Invalid NUMERIC".into()));
            }
        };
        Ok(Self {
            sign,
            point: 0,
            whole: "",
            fraction: "",
        })
    }

    fn parse(input: &'a str) -> Option<Self> {
        let sign = if input.starts_with('-') { -1 } else { 1 };
        let unsigned = input.strip_prefix(['-', '+']).unwrap_or(input);
        let (mantissa, exponent) = match unsigned.split_once(['e', 'E']) {
            Some((v, e)) => (v, e.parse::<i64>().ok()?),
            None => (unsigned, 0),
        };
        let (whole, fraction) = mantissa.split_once('.').unwrap_or((mantissa, ""));
        if whole.is_empty() && fraction.is_empty()
            || !whole
                .bytes()
                .chain(fraction.bytes())
                .all(|b| b.is_ascii_digit())
        {
            return None;
        }
        let whole = whole.trim_start_matches('0');
        let fraction = fraction.trim_end_matches('0');
        if whole.is_empty() && fraction.is_empty() {
            return Some(Self {
                sign: 0,
                point: 0,
                whole: "",
                fraction: "",
            });
        }
        let leading = if whole.is_empty() {
            fraction.len() - fraction.trim_start_matches('0').len()
        } else {
            0
        };
        let point = exponent.checked_add(whole.len() as i64 - leading as i64)?;
        let whole = if fraction.is_empty() {
            whole.trim_end_matches('0')
        } else {
            whole
        };
        Some(Self {
            sign,
            point,
            whole,
            fraction: &fraction[leading..],
        })
    }

    fn cmp(&self, rhs: &Decimal<'_>) -> Ordering {
        self.sign.cmp(&rhs.sign).then_with(|| {
            let ord = self.point.cmp(&rhs.point).then_with(|| {
                self.whole
                    .bytes()
                    .chain(self.fraction.bytes())
                    .cmp(rhs.whole.bytes().chain(rhs.fraction.bytes()))
            });
            if self.sign < 0 { ord.reverse() } else { ord }
        })
    }
}

fn split_predicate(raw: &str) -> (&str, &str) {
    let s = raw.trim();
    if let Some(literal) = s.strip_prefix('~') {
        return ("", literal);
    }
    [">=", "<=", ">", "<", "="]
        .into_iter()
        .find_map(|op| s.strip_prefix(op).map(|v| (op, v.trim())))
        .unwrap_or(("", s))
}

enum ColPredicate<'a> {
    Integer(CmpOp, i128),
    Decimal(CmpOp, Decimal<'a>),
    Float(CmpOp, f64),
    Exact(Needle),
    Contains(Needle),
    Never,
}

impl<'a> ColPredicate<'a> {
    fn parse(prefix: &str, value: &'a str, dtype: &DataType, numeric_text: bool) -> Option<Self> {
        let op = match prefix {
            ">=" => CmpOp::Ge,
            "<=" => CmpOp::Le,
            ">" => CmpOp::Gt,
            "<" => CmpOp::Lt,
            "=" => CmpOp::Eq,
            _ => return (!value.is_empty()).then(|| Self::Contains(Needle::new(value))),
        };
        let mut logical_type = dtype;
        while let DataType::Dictionary(_, values) = logical_type {
            logical_type = values.as_ref();
        }
        // Decide from the Arrow schema, never by guessing from a cell's contents:
        // "00123" and "123" are different identifiers, even on dictionary columns.
        Some(match logical_type {
            _ if numeric_text || logical_type.is_integer() || logical_type.is_decimal() => {
                if logical_type.is_integer()
                    && let Ok(v) = value.parse::<i128>()
                {
                    Self::Integer(op, v)
                } else {
                    Decimal::parse(value).map_or(Self::Never, |v| Self::Decimal(op, v))
                }
            }
            DataType::Float32 => value
                .parse::<f32>()
                .map_or(Self::Never, |v| Self::Float(op, v.into())),
            DataType::Float16 | DataType::Float64 => value
                .parse::<f64>()
                .map_or(Self::Never, |v| Self::Float(op, v)),
            _ if matches!(op, CmpOp::Eq) => Self::Exact(Needle::new(value)),
            // Ordering operators belong to numeric types, not text identifiers.
            _ => Self::Never,
        })
    }

    #[inline]
    fn matches(
        &self,
        reader: &ColumnReader<'_>,
        is_null: bool,
        row: usize,
        scratch: &mut String,
    ) -> bool {
        if is_null {
            return false;
        }
        match self {
            Self::Integer(op, target) => reader
                .integer(row)
                .is_some_and(|v| op.accepts(v.cmp(target))),
            Self::Decimal(op, target) => {
                scratch.clear();
                reader.write_text(row, scratch);
                Decimal::postgres(scratch).is_ok_and(|v| op.accepts(v.cmp(target)))
            }
            Self::Float(op, target) => {
                let value = match reader.float64(row) {
                    Some(v) => v,
                    None => {
                        scratch.clear();
                        reader.write_text(row, scratch);
                        let Ok(v) = scratch.parse() else {
                            return false;
                        };
                        v
                    }
                };
                value
                    .partial_cmp(target)
                    .is_some_and(|order| op.accepts(order))
            }
            Self::Exact(needle) => reader.equals_needle(row, needle, scratch),
            Self::Contains(needle) => reader.contains_needle(row, needle, scratch),
            Self::Never => false,
        }
    }
}

enum ColumnReader<'a> {
    AllNull,
    Bool(&'a BooleanArray),
    Int8(&'a Int8Array),
    Int16(&'a Int16Array),
    Int32(&'a Int32Array),
    UInt8(&'a UInt8Array),
    UInt16(&'a UInt16Array),
    UInt32(&'a UInt32Array),
    Int64(&'a Int64Array),
    UInt64(&'a UInt64Array),
    Float32(&'a Float32Array),
    Float64(&'a Float64Array),
    Utf8(&'a StringArray),
    LargeUtf8(&'a LargeStringArray),
    Utf8View(&'a StringViewArray),
    Dictionary(Box<ColumnReader<'a>>, Box<ColumnReader<'a>>),
    Date32(&'a Date32Array, ArrayFormatter<'a>),
    DecimalText(ArrayFormatter<'a>),
    FormattedFloat(ArrayFormatter<'a>),
    FormattedText(ArrayFormatter<'a>),
    DuckTimestamp(&'a TimestampNanosecondArray, ArrayFormatter<'a>),
    FallbackError(String),
}

impl<'a> ColumnReader<'a> {
    fn from_field(
        array: &'a ArrayRef,
        options: &FormatOptions<'a>,
        field: &arrow_schema::Field,
    ) -> Self {
        if field
            .metadata()
            .get("palier:logical")
            .is_some_and(|s| s == "duckdb:timestamp_ns")
            && let Some(values) = array.as_any().downcast_ref::<TimestampNanosecondArray>()
        {
            return match ArrayFormatter::try_new(values, options) {
                Ok(fmt) => Self::DuckTimestamp(values, fmt),
                Err(e) => Self::FallbackError(format!("<format error: {e}>")),
            };
        }
        Self::from_array(array.as_ref(), options)
    }

    fn from_array(array: &'a dyn Array, options: &FormatOptions<'a>) -> Self {
        let any = array.as_any();
        match array.data_type() {
            DataType::Null => Self::AllNull,
            DataType::Boolean => Self::Bool(any.downcast_ref::<BooleanArray>().unwrap()),
            DataType::Int8 => Self::Int8(any.downcast_ref::<Int8Array>().unwrap()),
            DataType::Int16 => Self::Int16(any.downcast_ref::<Int16Array>().unwrap()),
            DataType::Int32 => Self::Int32(any.downcast_ref::<Int32Array>().unwrap()),
            DataType::UInt8 => Self::UInt8(any.downcast_ref::<UInt8Array>().unwrap()),
            DataType::UInt16 => Self::UInt16(any.downcast_ref::<UInt16Array>().unwrap()),
            DataType::UInt32 => Self::UInt32(any.downcast_ref::<UInt32Array>().unwrap()),
            // Int64 / UInt64 stay strings in JSON so values above 2^53 never lose precision in JS.
            DataType::Int64 => Self::Int64(any.downcast_ref::<Int64Array>().unwrap()),
            DataType::UInt64 => Self::UInt64(any.downcast_ref::<UInt64Array>().unwrap()),
            DataType::Float32 => Self::Float32(any.downcast_ref::<Float32Array>().unwrap()),
            DataType::Float64 => Self::Float64(any.downcast_ref::<Float64Array>().unwrap()),
            DataType::Utf8 => Self::Utf8(any.downcast_ref::<StringArray>().unwrap()),
            DataType::LargeUtf8 => Self::LargeUtf8(any.downcast_ref::<LargeStringArray>().unwrap()),
            DataType::Utf8View => Self::Utf8View(any.downcast_ref::<StringViewArray>().unwrap()),
            DataType::Dictionary(..) => {
                let dict = array.as_any_dictionary();
                Self::Dictionary(
                    Box::new(Self::from_array(dict.keys(), options)),
                    Box::new(Self::from_array(dict.values().as_ref(), options)),
                )
            }
            DataType::Float16 => match ArrayFormatter::try_new(array, options) {
                Ok(fmt) => Self::FormattedFloat(fmt),
                Err(e) => Self::FallbackError(format!("<format error: {e}>")),
            },
            DataType::Date32 => {
                let dates = any.downcast_ref::<Date32Array>().unwrap();
                match ArrayFormatter::try_new(array, options) {
                    Ok(fmt) => Self::Date32(dates, fmt),
                    Err(e) => Self::FallbackError(format!("<format error: {e}>")),
                }
            }
            DataType::Decimal32(..)
            | DataType::Decimal64(..)
            | DataType::Decimal128(..)
            | DataType::Decimal256(..) => match ArrayFormatter::try_new(array, options) {
                Ok(fmt) => Self::DecimalText(fmt),
                Err(e) => Self::FallbackError(format!("<format error: {e}>")),
            },
            _ => match ArrayFormatter::try_new(array, options) {
                Ok(fmt) => Self::FormattedText(fmt),
                Err(e) => Self::FallbackError(format!("<format error: {e}>")),
            },
        }
    }

    #[inline]
    fn cell(&self, is_null: bool, row: usize) -> Value {
        if is_null {
            return Value::Null;
        }
        match self {
            Self::AllNull => Value::Null,
            Self::Bool(a) => Value::Bool(a.value(row)),
            Self::Int8(a) => Value::Number(Number::from(a.value(row))),
            Self::Int16(a) => Value::Number(Number::from(a.value(row))),
            Self::Int32(a) => Value::Number(Number::from(a.value(row))),
            Self::UInt8(a) => Value::Number(Number::from(a.value(row))),
            Self::UInt16(a) => Value::Number(Number::from(a.value(row))),
            Self::UInt32(a) => Value::Number(Number::from(a.value(row))),
            Self::Int64(a) => Value::String(a.value(row).to_string()),
            Self::UInt64(a) => Value::String(a.value(row).to_string()),
            Self::Float32(a) => {
                let v = f64::from(a.value(row));
                Number::from_f64(v).map_or_else(
                    || {
                        Value::String(
                            if v.is_nan() {
                                "NaN"
                            } else if v.is_sign_positive() {
                                "inf"
                            } else {
                                "-inf"
                            }
                            .into(),
                        )
                    },
                    Value::Number,
                )
            }
            Self::Float64(a) => {
                let v = a.value(row);
                Number::from_f64(v).map_or_else(
                    || {
                        Value::String(
                            if v.is_nan() {
                                "NaN"
                            } else if v.is_sign_positive() {
                                "inf"
                            } else {
                                "-inf"
                            }
                            .into(),
                        )
                    },
                    Value::Number,
                )
            }
            Self::Utf8(a) => Value::String(a.value(row).to_owned()),
            Self::LargeUtf8(a) => Value::String(a.value(row).to_owned()),
            Self::Utf8View(a) => Value::String(a.value(row).to_owned()),
            Self::Dictionary(keys, vals) => keys
                .integer(row)
                .and_then(|k| usize::try_from(k).ok())
                .map_or(Value::Null, |idx| vals.cell(false, idx)),
            Self::FormattedFloat(fmt) => {
                let text = fmt.value(row).to_string();
                text.parse::<f64>()
                    .ok()
                    .and_then(Number::from_f64)
                    .map_or(Value::String(text), Value::Number)
            }
            Self::FormattedText(fmt) | Self::DecimalText(fmt) | Self::Date32(_, fmt) => {
                Value::String(fmt.value(row).to_string())
            }
            Self::DuckTimestamp(_, _) => {
                let mut text = String::new();
                self.write_text(row, &mut text);
                Value::String(text)
            }
            Self::FallbackError(msg) => Value::String(msg.clone()),
        }
    }

    #[inline]
    fn float64(&self, row: usize) -> Option<f64> {
        match self {
            Self::Float32(a) => Some(f64::from(a.value(row))),
            Self::Float64(a) => Some(a.value(row)),
            Self::Dictionary(keys, vals) => keys
                .integer(row)
                .and_then(|k| usize::try_from(k).ok())
                .and_then(|idx| vals.float64(idx)),
            _ => None,
        }
    }

    #[inline]
    fn integer(&self, row: usize) -> Option<i128> {
        match self {
            Self::Int8(a) => Some(i128::from(a.value(row))),
            Self::Int16(a) => Some(i128::from(a.value(row))),
            Self::Int32(a) => Some(i128::from(a.value(row))),
            Self::UInt8(a) => Some(i128::from(a.value(row))),
            Self::UInt16(a) => Some(i128::from(a.value(row))),
            Self::UInt32(a) => Some(i128::from(a.value(row))),
            Self::Int64(a) => Some(i128::from(a.value(row))),
            Self::UInt64(a) => Some(i128::from(a.value(row))),
            Self::Dictionary(keys, vals) => keys
                .integer(row)
                .and_then(|k| usize::try_from(k).ok())
                .and_then(|idx| vals.integer(idx)),
            _ => None,
        }
    }

    #[inline]
    fn write_text(&self, row: usize, buf: &mut String) {
        match self {
            Self::AllNull => {}
            Self::Bool(a) => buf.push_str(if a.value(row) { "true" } else { "false" }),
            Self::Int8(a) => {
                let _ = write!(buf, "{}", a.value(row));
            }
            Self::Int16(a) => {
                let _ = write!(buf, "{}", a.value(row));
            }
            Self::Int32(a) => {
                let _ = write!(buf, "{}", a.value(row));
            }
            Self::UInt8(a) => {
                let _ = write!(buf, "{}", a.value(row));
            }
            Self::UInt16(a) => {
                let _ = write!(buf, "{}", a.value(row));
            }
            Self::UInt32(a) => {
                let _ = write!(buf, "{}", a.value(row));
            }
            Self::Int64(a) => {
                let _ = write!(buf, "{}", a.value(row));
            }
            Self::UInt64(a) => {
                let _ = write!(buf, "{}", a.value(row));
            }
            Self::Float32(a) => {
                let v = a.value(row);
                if v.is_nan() {
                    buf.push_str("NaN");
                } else if v.is_infinite() {
                    buf.push_str(if v.is_sign_positive() { "inf" } else { "-inf" });
                } else {
                    let _ = write!(buf, "{v}");
                }
            }
            Self::Float64(a) => {
                let v = a.value(row);
                if v.is_nan() {
                    buf.push_str("NaN");
                } else if v.is_infinite() {
                    buf.push_str(if v.is_sign_positive() { "inf" } else { "-inf" });
                } else {
                    let _ = write!(buf, "{v}");
                }
            }
            Self::Utf8(a) => buf.push_str(a.value(row)),
            Self::LargeUtf8(a) => buf.push_str(a.value(row)),
            Self::Utf8View(a) => buf.push_str(a.value(row)),
            Self::Dictionary(keys, vals) => {
                if let Some(idx) = keys.integer(row).and_then(|k| usize::try_from(k).ok()) {
                    vals.write_text(idx, buf);
                }
            }
            Self::FormattedFloat(fmt)
            | Self::FormattedText(fmt)
            | Self::DecimalText(fmt)
            | Self::Date32(_, fmt) => {
                let _ = write!(buf, "{}", fmt.value(row));
            }
            Self::DuckTimestamp(values, fmt) => match values.value(row) {
                i64::MAX => buf.push_str("infinity"),
                n if n == -i64::MAX => buf.push_str("-infinity"),
                _ => {
                    let _ = write!(buf, "{}", fmt.value(row));
                }
            },
            Self::FallbackError(msg) => buf.push_str(msg),
        }
    }

    #[inline]
    fn contains_needle(&self, row: usize, needle: &Needle, scratch: &mut String) -> bool {
        match self {
            Self::AllNull => false,
            Self::Utf8(a) => needle.matches_str(a.value(row)),
            Self::LargeUtf8(a) => needle.matches_str(a.value(row)),
            Self::Utf8View(a) => needle.matches_str(a.value(row)),
            Self::Bool(a) => needle.matches_str(if a.value(row) { "true" } else { "false" }),
            Self::Dictionary(keys, vals) => keys
                .integer(row)
                .and_then(|k| usize::try_from(k).ok())
                .is_some_and(|idx| vals.contains_needle(idx, needle, scratch)),
            _ => {
                scratch.clear();
                self.write_text(row, scratch);
                needle.matches_str(scratch)
            }
        }
    }

    #[inline]
    fn equals_needle(&self, row: usize, needle: &Needle, scratch: &mut String) -> bool {
        match self {
            Self::AllNull => false,
            Self::Utf8(a) => needle.eq_str(a.value(row)),
            Self::LargeUtf8(a) => needle.eq_str(a.value(row)),
            Self::Utf8View(a) => needle.eq_str(a.value(row)),
            Self::Bool(a) => needle.eq_str(if a.value(row) { "true" } else { "false" }),
            Self::Dictionary(keys, vals) => keys
                .integer(row)
                .and_then(|k| usize::try_from(k).ok())
                .is_some_and(|idx| vals.equals_needle(idx, needle, scratch)),
            _ => {
                scratch.clear();
                self.write_text(row, scratch);
                needle.eq_str(scratch)
            }
        }
    }

    #[inline]
    fn write_xlsx_cell(
        &self,
        row: usize,
        col: &str,
        excel_row: usize,
        native_excel_types: bool,
        scratch: &mut String,
        out: &mut String,
    ) {
        match self {
            Self::AllNull => {}
            Self::Bool(a) => {
                let b = if a.value(row) { '1' } else { '0' };
                let _ = write!(out, r#"<c r="{col}{excel_row}" t="b"><v>{b}</v></c>"#);
            }
            Self::Int8(a) => {
                let _ = write!(
                    out,
                    r#"<c r="{col}{excel_row}"><v>{}</v></c>"#,
                    a.value(row)
                );
            }
            Self::Int16(a) => {
                let _ = write!(
                    out,
                    r#"<c r="{col}{excel_row}"><v>{}</v></c>"#,
                    a.value(row)
                );
            }
            Self::Int32(a) => {
                let _ = write!(
                    out,
                    r#"<c r="{col}{excel_row}"><v>{}</v></c>"#,
                    a.value(row)
                );
            }
            Self::Int64(a) if a.value(row).unsigned_abs() >= 1_000_000_000_000_000 => {
                let _ = write!(
                    out,
                    r#"<c r="{col}{excel_row}" t="inlineStr"><is><t>{}</t></is></c>"#,
                    a.value(row)
                );
            }
            Self::UInt64(a) if a.value(row) >= 1_000_000_000_000_000 => {
                let _ = write!(
                    out,
                    r#"<c r="{col}{excel_row}" t="inlineStr"><is><t>{}</t></is></c>"#,
                    a.value(row)
                );
            }
            Self::Int64(a) => {
                let _ = write!(
                    out,
                    r#"<c r="{col}{excel_row}"><v>{}</v></c>"#,
                    a.value(row)
                );
            }
            Self::UInt8(a) => {
                let _ = write!(
                    out,
                    r#"<c r="{col}{excel_row}"><v>{}</v></c>"#,
                    a.value(row)
                );
            }
            Self::UInt16(a) => {
                let _ = write!(
                    out,
                    r#"<c r="{col}{excel_row}"><v>{}</v></c>"#,
                    a.value(row)
                );
            }
            Self::UInt32(a) => {
                let _ = write!(
                    out,
                    r#"<c r="{col}{excel_row}"><v>{}</v></c>"#,
                    a.value(row)
                );
            }
            Self::UInt64(a) => {
                let _ = write!(
                    out,
                    r#"<c r="{col}{excel_row}"><v>{}</v></c>"#,
                    a.value(row)
                );
            }
            Self::Float32(a) => {
                let v = a.value(row);
                if v.is_finite() {
                    let _ = write!(out, r#"<c r="{col}{excel_row}"><v>{v}</v></c>"#);
                } else {
                    let s = if v.is_nan() {
                        "NaN"
                    } else if v.is_sign_positive() {
                        "inf"
                    } else {
                        "-inf"
                    };
                    let _ = write!(
                        out,
                        r#"<c r="{col}{excel_row}" t="inlineStr"><is><t>{s}</t></is></c>"#
                    );
                }
            }
            Self::Float64(a) => {
                let v = a.value(row);
                if v.is_finite() {
                    let _ = write!(out, r#"<c r="{col}{excel_row}"><v>{v}</v></c>"#);
                } else {
                    let s = if v.is_nan() {
                        "NaN"
                    } else if v.is_sign_positive() {
                        "inf"
                    } else {
                        "-inf"
                    };
                    let _ = write!(
                        out,
                        r#"<c r="{col}{excel_row}" t="inlineStr"><is><t>{s}</t></is></c>"#
                    );
                }
            }
            Self::Utf8(a) => {
                let _ = write!(out, r#"<c r="{col}{excel_row}" t="inlineStr"><is>"#);
                write_xml_text_elem(out, a.value(row));
                out.push_str("</is></c>");
            }
            Self::LargeUtf8(a) => {
                let _ = write!(out, r#"<c r="{col}{excel_row}" t="inlineStr"><is>"#);
                write_xml_text_elem(out, a.value(row));
                out.push_str("</is></c>");
            }
            Self::Utf8View(a) => {
                let _ = write!(out, r#"<c r="{col}{excel_row}" t="inlineStr"><is>"#);
                write_xml_text_elem(out, a.value(row));
                out.push_str("</is></c>");
            }
            Self::Dictionary(keys, vals) => {
                if let Some(idx) = keys.integer(row).and_then(|k| usize::try_from(k).ok()) {
                    vals.write_xlsx_cell(idx, col, excel_row, native_excel_types, scratch, out);
                }
            }
            Self::Date32(dates, fmt) => {
                let days = dates.value(row);
                // 1900-03-01 is day -25508 from Unix epoch; avoids Excel's 1900-02-29 leap bug.
                if native_excel_types && days >= -25_508 {
                    let serial = i64::from(days) + 25_569;
                    let _ = write!(out, r#"<c r="{col}{excel_row}" s="2"><v>{serial}</v></c>"#);
                    return;
                }
                scratch.clear();
                let _ = write!(scratch, "{}", fmt.value(row));
                let _ = write!(out, r#"<c r="{col}{excel_row}" t="inlineStr"><is>"#);
                write_xml_text_elem(out, scratch);
                out.push_str("</is></c>");
            }
            Self::DecimalText(fmt) => {
                scratch.clear();
                let _ = write!(scratch, "{}", fmt.value(row));
                if native_excel_types && decimal_fits_excel_number(scratch) {
                    let _ = write!(out, r#"<c r="{col}{excel_row}"><v>{scratch}</v></c>"#);
                    return;
                }
                let _ = write!(out, r#"<c r="{col}{excel_row}" t="inlineStr"><is>"#);
                write_xml_text_elem(out, scratch);
                out.push_str("</is></c>");
            }
            Self::FormattedFloat(fmt) => {
                scratch.clear();
                let _ = write!(scratch, "{}", fmt.value(row));
                if let Ok(v) = scratch.parse::<f64>()
                    && v.is_finite()
                {
                    let _ = write!(out, r#"<c r="{col}{excel_row}"><v>{v}</v></c>"#);
                    return;
                }
                let _ = write!(out, r#"<c r="{col}{excel_row}" t="inlineStr"><is>"#);
                write_xml_text_elem(out, scratch);
                out.push_str("</is></c>");
            }
            Self::FormattedText(fmt) | Self::DuckTimestamp(_, fmt) => {
                scratch.clear();
                let _ = write!(scratch, "{}", fmt.value(row));
                let _ = write!(out, r#"<c r="{col}{excel_row}" t="inlineStr"><is>"#);
                write_xml_text_elem(out, scratch);
                out.push_str("</is></c>");
            }
            Self::FallbackError(msg) => {
                let _ = write!(out, r#"<c r="{col}{excel_row}" t="inlineStr"><is>"#);
                write_xml_text_elem(out, msg);
                out.push_str("</is></c>");
            }
        }
    }
}

fn to_rows(
    columns: &[ArrayRef],
    count: usize,
    schema: &arrow_schema::Schema,
) -> Result<Vec<Vec<Value>>, ArrowError> {
    let options = FormatOptions::default().with_display_error(true);
    let readers: Vec<_> = columns
        .iter()
        .enumerate()
        .map(|(i, c)| {
            (
                ColumnReader::from_field(c, &options, schema.field(i)),
                c.logical_nulls(),
            )
        })
        .collect();
    let mut rows = Vec::with_capacity(count);
    for row in 0..count {
        let mut out = Vec::with_capacity(columns.len());
        for (reader, nulls) in &readers {
            let is_null = nulls.as_ref().is_some_and(|nb| nb.is_null(row));
            out.push(reader.cell(is_null, row));
        }
        rows.push(out);
    }
    Ok(rows)
}

fn decimal_fits_excel_number(s: &str) -> bool {
    let trimmed = s.strip_prefix(['-', '+']).unwrap_or(s);
    let mut digits = 0usize;
    let mut seen_nonzero = false;
    let mut trailing_zeros = 0usize;
    for b in trimmed.bytes() {
        match b {
            b'0' => {
                if seen_nonzero {
                    digits += 1;
                    trailing_zeros += 1;
                }
            }
            b'1'..=b'9' => {
                seen_nonzero = true;
                digits += 1;
                trailing_zeros = 0;
            }
            b'.' => {}
            _ => return false,
        }
    }
    let significant = digits.saturating_sub(trailing_zeros);
    significant <= 15 && s.parse::<f64>().is_ok_and(f64::is_finite)
}

fn write_csv_field_opt(out: &mut Vec<u8>, s: &str, safe_formulas: bool) {
    if safe_formulas && needs_formula_neutralization(s) {
        let mut neutralized = String::with_capacity(s.len() + 1);
        neutralized.push('\'');
        neutralized.push_str(s);
        write_csv_field(out, &neutralized);
        return;
    }
    write_csv_field(out, s);
}

fn needs_formula_neutralization(s: &str) -> bool {
    let bytes = s.as_bytes();
    let Some(&first) = bytes.first() else {
        return false;
    };
    if matches!(first, b'=' | b'+' | b'-' | b'@' | b'\t' | b'\r') {
        return true;
    }
    let trimmed = s.trim_start_matches(' ');
    trimmed
        .as_bytes()
        .first()
        .is_some_and(|&b| matches!(b, b'=' | b'+' | b'-' | b'@' | b'\t' | b'\r'))
}

fn write_csv_field(out: &mut Vec<u8>, s: &str) {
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

struct XlsxWriter {
    archive: WorksheetZip,
    // Sheet coordinates span Arrow lots; the input offset is lot-local.
    start: usize,
    total: usize,
    columns: Vec<(String, usize)>,
    part: SheetPart,
    col: usize,
    native_excel_types: bool,
}

// Measure formatted Arrow values without building an unbounded string when a
// nested value would exceed Excel's cell limit. Excel counts UTF-16 code units.
#[derive(Default)]
struct CellWidth(usize);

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
                | ColumnReader::DecimalText(_)
                | ColumnReader::Date32(_, _)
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
                    ColumnReader::FormattedText(fmt)
                    | ColumnReader::DecimalText(fmt)
                    | ColumnReader::Date32(_, fmt)
                    | ColumnReader::DuckTimestamp(_, fmt) => {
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

    fn new(view: &TableExport, native_excel_types: bool) -> Result<Self, ArrowError> {
        let columns = Self::validate_columns(view, 0)?;
        let ncols = columns.len();
        Ok(Self {
            archive: WorksheetZip::new(native_excel_types),
            start: 0,
            total: view.rows,
            columns,
            part: if ncols == 0 {
                SheetPart::Data
            } else {
                SheetPart::Widths
            },
            col: 0,
            native_excel_types,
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
                                self.native_excel_types,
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

fn xlsx_col_name(mut idx: usize) -> String {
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

fn write_xml_text_elem(out: &mut String, s: &str) {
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

const XLSX_STYLES_NATIVE: &str = concat!(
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
    r#"<cellXfs count="3">"#,
    r#"<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>"#,
    r#"<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>"#,
    r#"<xf numFmtId="14" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>"#,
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

fn crc32_update(previous: u32, data: &[u8]) -> u32 {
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
    compressed_size: u64,
    uncompressed_size: u64,
    method: u16,
    offset: u32,
}

impl ZipEntry {
    // Static OOXML parts are STORED; the streamed sheet uses DEFLATE (method 8)
    // with flag 3, ZIP64 sizes, and a trailing data descriptor.
    fn header(&self, out: &mut Vec<u8>, central: bool) {
        let streamed = self.name == XLSX_SHEET;
        let version: u16 = if streamed { 45 } else { 20 };
        let flags: u16 = if streamed { 8 } else { 0 };
        let comp = if streamed {
            u32::MAX
        } else {
            u32::try_from(self.compressed_size).expect("static OOXML part")
        };
        let uncomp = if streamed {
            u32::MAX
        } else {
            u32::try_from(self.uncompressed_size).expect("static OOXML part")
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
        out.extend_from_slice(&self.method.to_le_bytes());
        out.extend_from_slice(&[0, 0, 0x21, 0]); // time 00:00, date 1980-01-01
        out.extend_from_slice(&self.crc.to_le_bytes());
        out.extend_from_slice(&comp.to_le_bytes());
        out.extend_from_slice(&uncomp.to_le_bytes());
        out.extend_from_slice(&(self.name.len() as u16).to_le_bytes());
        out.extend_from_slice(&extra.to_le_bytes());
        if central {
            out.extend_from_slice(&[0; 10]); // no comment, single disk, no attributes
            out.extend_from_slice(&self.offset.to_le_bytes());
        }
        out.extend_from_slice(self.name.as_bytes());
        if streamed {
            // PKWARE APPNOTE 4.5.3: Original (uncompressed) size first, then compressed size.
            out.extend_from_slice(&[1, 0, 16, 0]); // ZIP64 extended information
            out.extend_from_slice(&self.uncompressed_size.to_le_bytes());
            out.extend_from_slice(&self.compressed_size.to_le_bytes());
        }
    }
}

/// The only retained ZIP data is a small directory for the six fixed parts plus
/// the streaming DEFLATE state. Sheet bytes are compressed once on the fly.
struct WorksheetZip {
    directory: Vec<u8>,
    data_offset: u64,
    sheet_offset: u32,
    crc: u32,
    size: u64,
    compressed_size: u64,
    encoder: Option<DeflateEncoder<Vec<u8>>>,
    native_excel_types: bool,
}

impl WorksheetZip {
    fn new(native_excel_types: bool) -> Self {
        Self {
            directory: Vec::new(),
            data_offset: 0,
            sheet_offset: 0,
            crc: 0,
            size: 0,
            compressed_size: 0,
            encoder: Some(DeflateEncoder::new(Vec::new(), Compression::fast())),
            native_excel_types,
        }
    }

    fn emit(&mut self, data: Vec<u8>, last: bool) -> Vec<u8> {
        let mut out = if self.size == 0 {
            let mut head = Vec::with_capacity(4096);
            for (name, raw_body) in XLSX_PARTS {
                let body = if name == "xl/styles.xml" && self.native_excel_types {
                    XLSX_STYLES_NATIVE
                } else {
                    raw_body
                };
                let entry = ZipEntry {
                    name,
                    crc: crc32_update(0, body.as_bytes()),
                    compressed_size: body.len() as u64,
                    uncompressed_size: body.len() as u64,
                    method: 0,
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
                compressed_size: 0,
                uncompressed_size: 0,
                method: 8, // DEFLATE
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
        if let Some(enc) = self.encoder.as_mut() {
            let _ = enc.write_all(&data);
            if !last {
                let _ = enc.flush();
                let chunk = std::mem::take(enc.get_mut());
                self.compressed_size += chunk.len() as u64;
                if out.is_empty() {
                    out = chunk;
                } else {
                    out.extend_from_slice(&chunk);
                }
            }
        }
        if last {
            if let Some(enc) = self.encoder.take()
                && let Ok(tail) = enc.finish()
            {
                self.compressed_size += tail.len() as u64;
                if out.is_empty() {
                    out = tail;
                } else {
                    out.extend_from_slice(&tail);
                }
            }
            self.finish(&mut out);
        }
        out
    }

    fn finish(&mut self, out: &mut Vec<u8>) {
        // ZIP64 Data Descriptor: CRC-32, Compressed Size, Uncompressed Size.
        out.extend_from_slice(b"PK\x07\x08");
        out.extend_from_slice(&self.crc.to_le_bytes());
        out.extend_from_slice(&self.compressed_size.to_le_bytes());
        out.extend_from_slice(&self.size.to_le_bytes());
        let cd_offset = self.data_offset + self.compressed_size + 24; // includes ZIP64 descriptor
        ZipEntry {
            name: XLSX_SHEET,
            offset: self.sheet_offset,
            compressed_size: self.compressed_size,
            uncompressed_size: self.size,
            method: 8,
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

#[cfg(test)]
#[path = "tables_tests.rs"]
mod tests;
