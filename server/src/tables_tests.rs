#![cfg(test)]

use std::sync::Arc;

use arrow_array::{Float64Array, StringArray};
use arrow_ipc::writer::StreamWriter;
use serde_json::json;

use super::*;

fn unzip_sheet_xml(zip_bytes: &[u8]) -> String {
    use flate2::read::DeflateDecoder;
    use std::io::Read as _;

    // Walk local file headers from byte 0 to find xl/worksheets/sheet1.xml,
    // verify DEFLATE method (8), and inflate up to the ZIP64 data descriptor.
    let mut cursor = 0usize;
    while cursor + 30 <= zip_bytes.len() && &zip_bytes[cursor..cursor + 4] == b"PK\x03\x04" {
        let method = u16::from_le_bytes([zip_bytes[cursor + 8], zip_bytes[cursor + 9]]);
        let comp_u32 = u32::from_le_bytes(zip_bytes[cursor + 18..cursor + 22].try_into().unwrap());
        let name_len =
            u16::from_le_bytes([zip_bytes[cursor + 26], zip_bytes[cursor + 27]]) as usize;
        let extra_len =
            u16::from_le_bytes([zip_bytes[cursor + 28], zip_bytes[cursor + 29]]) as usize;
        let name_start = cursor + 30;
        let name = std::str::from_utf8(&zip_bytes[name_start..name_start + name_len]).unwrap();
        let data_start = name_start + name_len + extra_len;
        if name == XLSX_SHEET {
            assert_eq!(method, 8, "sheet1.xml must be DEFLATE-compressed");
            let dd_pos = zip_bytes[data_start..]
                .windows(4)
                .position(|w| w == b"PK\x07\x08")
                .expect("ZIP64 data descriptor present")
                + data_start;
            let compressed = &zip_bytes[data_start..dd_pos];
            let dd_crc = u32::from_le_bytes(zip_bytes[dd_pos + 4..dd_pos + 8].try_into().unwrap());
            let dd_comp =
                u64::from_le_bytes(zip_bytes[dd_pos + 8..dd_pos + 16].try_into().unwrap());
            let dd_uncomp =
                u64::from_le_bytes(zip_bytes[dd_pos + 16..dd_pos + 24].try_into().unwrap());
            assert_eq!(dd_comp, compressed.len() as u64);
            let mut decoder = DeflateDecoder::new(compressed);
            let mut xml = Vec::new();
            decoder.read_to_end(&mut xml).expect("valid DEFLATE stream");
            assert_eq!(dd_uncomp, xml.len() as u64);
            assert_eq!(dd_crc, crc32_update(0, &xml));
            return String::from_utf8(xml).expect("valid UTF-8 sheet XML");
        }
        cursor = data_start + comp_u32 as usize;
    }
    panic!("sheet1.xml local header not found in ZIP");
}

fn to_table(batch: RecordBatch) -> Table {
    let mut bytes = Vec::new();
    {
        let mut writer = StreamWriter::try_new(&mut bytes, &batch.schema()).unwrap();
        writer.write(&batch).unwrap();
        writer.finish().unwrap();
    }
    Table::from_ipc(bytes).unwrap()
}

#[test]
fn remote_xlsx_rejects_an_invalid_date_after_the_first_batch() {
    let part = |day: i32| {
        let dates = arrow_array::Date32Array::from(vec![day]);
        to_table(RecordBatch::try_from_iter([("day", Arc::new(dates) as ArrayRef)]).unwrap())
    };
    let mut first = TableExport::remote_part(part(0), None, true, 2, false).unwrap();
    while !first.finished() {
        first.next_chunk().unwrap();
    }
    let error = TableExport::remote_part(part(i32::MAX), Some(first), true, 2, true)
        .err()
        .expect("an invalid second row must not become an empty cell");
    assert!(error.to_string().contains("A3"), "{error}");
}

fn sample() -> Table {
    let batch = RecordBatch::try_from_iter([
        (
            "name",
            Arc::new(StringArray::from(vec![Some("b"), None, Some("a")])) as ArrayRef,
        ),
        (
            "value",
            Arc::new(Float64Array::from(vec![2.5, 3.0, 1.0])) as ArrayRef,
        ),
    ])
    .unwrap();
    to_table(batch)
}

#[test]
fn projections_validate_positions_and_use_local_indices() {
    let parent = Arc::new(sample());
    let bytes = |values: &[u32]| {
        values
            .iter()
            .flat_map(|i| i.to_le_bytes())
            .collect::<Vec<_>>()
    };
    let slice = parent.project("root".into(), &bytes(&[0, 2])).unwrap();
    let page = slice
        .page(
            0,
            5,
            Some(Order {
                column: 1,
                descending: false,
            }),
        )
        .unwrap();
    assert_eq!(page.total, 2);
    assert_eq!(page.indices, vec![1, 0]);
    assert_eq!(page.rows[0][0], json!("a"));
    let empty = parent.project("root".into(), &[]).unwrap();
    assert_eq!(empty.page(0, 5, None).unwrap().total, 0);
    assert!(slice.project("child".into(), &bytes(&[0])).is_err());
    for invalid in [vec![0], bytes(&[0, 3]), bytes(&[0, 0]), bytes(&[2, 1])] {
        assert!(parent.project("root".into(), &invalid).is_err());
    }
}

#[test]
fn projected_parent_is_private_and_released_with_the_last_view() {
    use crate::session::Session;
    let mut session = Session::new();
    let set = |s: &mut Session, name: &str| {
        s.set(
            "t".into(),
            "main".into(),
            serde_json::from_str("[0]").unwrap(),
            "dataframe".into(),
            true,
            serde_json::from_value(json!({"ref":name})).unwrap(),
        )
    };
    let parent = Arc::new(sample());
    let weak = Arc::downgrade(&parent);
    let size = parent.approx_bytes();
    session.add_table("root".into(), parent.clone());
    set(&mut session, "root");
    let projection = parent.project("root".into(), &1u32.to_le_bytes()).unwrap();
    let total = size + projection.approx_bytes();
    session.add_table("a".into(), projection);
    assert_eq!(session.table_bytes(), total);
    set(&mut session, "a");
    assert!(session.table("root").is_none());
    assert!(session.slice_source("a", "other").is_none());
    assert!(Session::new().slice_source("a", "root").is_none());
    assert_eq!(session.table_bytes(), total);
    assert!(Arc::ptr_eq(
        &session.slice_source("a", "root").unwrap(),
        &parent
    ));
    drop(parent);
    session.delete("t");
    assert!(weak.upgrade().is_none());
    assert_eq!(session.table_bytes(), 0);
}

#[test]
fn pages_in_original_order() {
    let page = sample().page(1, 10, None).unwrap();
    assert_eq!(
        page,
        Page {
            offset: 1,
            total: 3,
            unfiltered_total: 3,
            rows: vec![vec![Value::Null, json!(3.0)], vec![json!("a"), json!(1.0)]],
            indices: vec![1, 2],
        }
    );
}

#[test]
fn sorts_the_whole_table_and_puts_nulls_last() {
    let table = sample();
    let asc = table
        .page(
            0,
            10,
            Some(Order {
                column: 0,
                descending: false,
            }),
        )
        .unwrap();
    assert_eq!(
        asc.rows.iter().map(|r| r[0].clone()).collect::<Vec<_>>(),
        [json!("a"), json!("b"), Value::Null]
    );
    assert_eq!(asc.indices, vec![2, 0, 1]);
    assert_eq!(asc.unfiltered_total, 3);
    let desc = table
        .page(
            0,
            10,
            Some(Order {
                column: 0,
                descending: true,
            }),
        )
        .unwrap();
    assert_eq!(
        desc.rows.iter().map(|r| r[0].clone()).collect::<Vec<_>>(),
        [json!("b"), json!("a"), Value::Null]
    );
    assert_eq!(desc.indices, vec![0, 2, 1]);
}

#[test]
fn out_of_range_requests_are_harmless() {
    assert!(sample().page(99, 10, None).unwrap().rows.is_empty());
    assert!(
        sample()
            .page(
                0,
                10,
                Some(Order {
                    column: 9,
                    descending: false
                })
            )
            .is_err()
    );
    assert!(Table::from_ipc(vec![1, 2, 3]).is_err());
}

#[test]
fn typed_arrow_readers_preserve_js_precision_and_special_floats() {
    use arrow_array::{BooleanArray, Date32Array, Int32Array, Int64Array};
    let batch = RecordBatch::try_from_iter([
        (
            "flag",
            Arc::new(BooleanArray::from(vec![Some(true), Some(false), None])) as ArrayRef,
        ),
        (
            "i32",
            Arc::new(Int32Array::from(vec![Some(-7), Some(42), None])) as ArrayRef,
        ),
        (
            "i64",
            Arc::new(Int64Array::from(vec![
                Some(9_007_199_254_740_993i64),
                Some(5),
                None,
            ])) as ArrayRef,
        ),
        (
            "f64",
            Arc::new(Float64Array::from(vec![
                Some(1.5),
                Some(f64::NAN),
                Some(f64::NEG_INFINITY),
            ])) as ArrayRef,
        ),
        (
            "day",
            Arc::new(Date32Array::from(vec![Some(0), None, Some(1)])) as ArrayRef,
        ),
    ])
    .unwrap();
    let page = to_table(batch).page(0, 10, None).unwrap();
    assert_eq!(
        page.rows[0],
        vec![
            json!(true),
            json!(-7),
            json!("9007199254740993"),
            json!(1.5),
            json!("1970-01-01")
        ]
    );
    assert_eq!(
        page.rows[1],
        vec![
            json!(false),
            json!(42),
            json!("5"),
            json!("NaN"),
            Value::Null
        ]
    );
    assert_eq!(
        page.rows[2],
        vec![
            Value::Null,
            Value::Null,
            Value::Null,
            json!("-inf"),
            json!("1970-01-02")
        ]
    );
}

#[test]
fn timezone_timestamps_and_null_and_dict_nulls_render_cleanly() {
    use arrow_array::types::Int8Type;
    use arrow_array::{DictionaryArray, NullArray, TimestampMicrosecondArray};
    let ts = TimestampMicrosecondArray::from(vec![Some(0), None]).with_timezone("UTC");
    let nulls = NullArray::new(2);
    let keys = Int8Array::from(vec![Some(0), Some(1)]);
    let vals = Arc::new(StringArray::from(vec![Some("ok"), None])) as ArrayRef;
    let dict = DictionaryArray::<Int8Type>::try_new(keys, vals).unwrap();
    let batch = RecordBatch::try_from_iter([
        ("ts", Arc::new(ts) as ArrayRef),
        ("n", Arc::new(nulls) as ArrayRef),
        ("d", Arc::new(dict) as ArrayRef),
    ])
    .unwrap();
    let page = to_table(batch).page(0, 10, None).unwrap();
    assert_eq!(page.rows[0][0], json!("1970-01-01T00:00:00Z"));
    assert_eq!(page.rows[0][1], Value::Null);
    assert_eq!(page.rows[0][2], json!("ok"));
    assert_eq!(page.rows[1][0], Value::Null);
    assert_eq!(page.rows[1][1], Value::Null);
    assert_eq!(page.rows[1][2], Value::Null);
}

#[test]
fn decimal_comparison_handles_scales_signs_and_zero_without_rounding() {
    for (lhs, rhs, order) in [
        ("-0.003400", "-34e-4", Ordering::Equal),
        ("-0.00", "0e+4", Ordering::Equal),
        ("+45.00", "450e-1", Ordering::Equal),
        ("-45.00000000000001", "-45", Ordering::Less),
        ("1.006", "1.06", Ordering::Less),
        ("-2", "-2.1", Ordering::Greater),
        (
            "999999999999999999999999.1000001",
            "999999999999999999999999.1000000",
            Ordering::Greater,
        ),
        (
            "18446744073709551615",
            "18446744073709551614.99",
            Ordering::Greater,
        ),
    ] {
        assert_eq!(
            Decimal::parse(lhs)
                .unwrap()
                .cmp(&Decimal::parse(rhs).unwrap()),
            order,
            "{lhs} {rhs}"
        );
    }
    for invalid in [
        "",
        "+",
        "1.2.3",
        ".",
        "1e",
        "1e999999999999999999999",
        "inf",
        "NaN",
    ] {
        assert!(Decimal::parse(invalid).is_none());
    }
}

#[test]
fn global_search_includes_unicode_matches_for_ascii_queries() {
    let table = to_table(
        RecordBatch::try_from_iter([(
            "city",
            Arc::new(StringArray::from(vec!["Kyoto", "KYOTO", "İzmir", "Oslo"])) as ArrayRef,
        )])
        .unwrap(),
    );
    for (query, expected) in [("kyo", vec![0, 1]), ("i", vec![2])] {
        let filter = TableFilter {
            query: Some(query.to_owned()),
            ..Default::default()
        };
        assert_eq!(
            table.page_filtered(0, 10, None, &filter).unwrap().indices,
            expected
        );
    }
}

#[test]
fn text_filters_match_the_lowercased_display_oracle() {
    use arrow_array::{Date32Array, DictionaryArray, types::Int8Type};
    let labels = vec![
        Some("K"),
        Some("Kiwi"),
        Some("ΟΣ"),
        Some("ΟΣΑ"),
        Some("İ"),
        None,
    ];
    let dictionary: DictionaryArray<Int8Type> = labels.iter().copied().collect();
    let table = to_table(
        RecordBatch::try_from_iter([
            ("text", Arc::new(StringArray::from(labels)) as ArrayRef),
            ("dict", Arc::new(dictionary) as ArrayRef),
            (
                "flag",
                Arc::new(BooleanArray::from(vec![
                    true, false, true, false, true, false,
                ])) as ArrayRef,
            ),
            (
                "day",
                Arc::new(Date32Array::from(vec![0, 1, 2, 3, 4, 5])) as ArrayRef,
            ),
        ])
        .unwrap(),
    );
    let rows = table.page(0, 10, None).unwrap().rows;
    for raw in ["k", "K", "ΟΣ", "οσ", "i", "TRUE", "1970-01-02"] {
        let needle = raw.to_lowercase();
        for col in 0..4 {
            for exact in [false, true] {
                let expected: Vec<_> = rows
                    .iter()
                    .enumerate()
                    .filter_map(|(i, row)| {
                        let value = &row[col];
                        let text = value
                            .as_str()
                            .map_or_else(|| value.to_string(), str::to_owned)
                            .to_lowercase();
                        let hit = if exact {
                            text == needle
                        } else {
                            text.contains(&needle)
                        };
                        (!value.is_null() && hit).then_some(i)
                    })
                    .collect();
                let expr = if exact {
                    format!("={raw}")
                } else {
                    raw.to_owned()
                };
                let filter = TableFilter {
                    query: None,
                    column_filters: vec![(col, expr)],
                };
                assert_eq!(
                    table.page_filtered(0, 10, None, &filter).unwrap().indices,
                    expected,
                    "{raw} {col} {exact}"
                );
            }
        }
    }
}

#[test]
fn column_filters_respect_identifiers_exact_integers_and_float_widths() {
    let batch = RecordBatch::try_from_iter([
        (
            "code",
            Arc::new(StringArray::from(vec!["00123", "123", "00123.0"])) as ArrayRef,
        ),
        (
            "id",
            Arc::new(Int64Array::from(vec![
                9_007_199_254_740_992,
                9_007_199_254_740_993,
                i64::MIN,
            ])) as ArrayRef,
        ),
        (
            "uid",
            Arc::new(UInt64Array::from(vec![u64::MAX - 1, u64::MAX, 0])) as ArrayRef,
        ),
        (
            "float",
            Arc::new(Float32Array::from(vec![0.1, 0.9, f32::NAN])) as ArrayRef,
        ),
    ])
    .unwrap();
    let table = to_table(batch);
    for (column, expression, expected) in [
        (0, "=00123", vec![0]),
        (0, "=123", vec![1]),
        (1, "=9007199254740993", vec![1]),
        (1, ">=9007199254740992.9", vec![1]),
        (1, "<-9223372036854775807", vec![2]),
        (2, "<18446744073709551615", vec![0, 2]),
        (2, "=18446744073709551615", vec![1]),
        (2, ">=-1", vec![0, 1, 2]),
        (3, "=0.1", vec![0]),
    ] {
        let filter = TableFilter {
            query: None,
            column_filters: vec![(column, expression.into())],
        };
        let page = table.page_filtered(0, 10, None, &filter).unwrap();
        assert_eq!(page.indices, expected, "{expression}");
    }
    let bytes = table
        .export_xlsx(None, &TableFilter::default())
        .unwrap()
        .collect_bytes()
        .unwrap();
    let xml = unzip_sheet_xml(&bytes);
    assert!(xml.contains(r#"<c r="B4" t="inlineStr"><is><t>-9223372036854775808</t>"#));
    assert!(xml.contains(r#"<c r="C3" t="inlineStr"><is><t>18446744073709551615</t>"#));
}

#[test]
fn filters_by_query_numeric_ops_and_sorts_filtered_rows() {
    let batch = RecordBatch::try_from_iter([
        (
            "city",
            Arc::new(LargeStringArray::from(vec![
                Some("Paris"),
                Some("Lyon"),
                Some("Marseille"),
                Some("Paris Nord"),
                None,
            ])) as ArrayRef,
        ),
        (
            "revenue",
            Arc::new(Float64Array::from(vec![100.0, 250.0, 50.0, 400.0, 999.0])) as ArrayRef,
        ),
    ])
    .unwrap();
    let table = to_table(batch);
    assert!(table.approx_bytes() > 0);

    // Case-insensitive global substring + descending sort on revenue.
    let filter = TableFilter {
        query: Some("PARIS".into()),
        column_filters: vec![],
    };
    let page = table
        .page_filtered(
            0,
            10,
            Some(Order {
                column: 1,
                descending: true,
            }),
            &filter,
        )
        .unwrap();
    assert_eq!(page.total, 2);
    assert_eq!(page.unfiltered_total, 5);
    assert_eq!(page.indices, vec![3, 0]);
    assert_eq!(page.rows[0], vec![json!("Paris Nord"), json!(400.0)]);
    assert_eq!(page.rows[1], vec![json!("Paris"), json!(100.0)]);

    // Numeric column filter >= 200 combined with ascending sort.
    let num_filter = TableFilter {
        query: None,
        column_filters: vec![(1, ">= 200".into())],
    };
    let p2 = table
        .page_filtered(
            0,
            10,
            Some(Order {
                column: 1,
                descending: false,
            }),
            &num_filter,
        )
        .unwrap();
    assert_eq!(p2.total, 3);
    assert_eq!(p2.indices, vec![1, 3, 4]);

    // Strict inequality < 100.
    let lt_filter = TableFilter {
        query: None,
        column_filters: vec![(1, "< 100".into())],
    };
    let p3 = table.page_filtered(0, 10, None, &lt_filter).unwrap();
    assert_eq!(p3.total, 1);
    assert_eq!(p3.indices, vec![2]);

    // Exact equality = 250.
    let eq_filter = TableFilter {
        query: None,
        column_filters: vec![(1, "=250".into())],
    };
    let p4 = table.page_filtered(0, 10, None, &eq_filter).unwrap();
    assert_eq!(p4.total, 1);
    assert_eq!(p4.indices, vec![1]);

    // Invalid filter column index returns error.
    let bad = TableFilter {
        query: None,
        column_filters: vec![(9, "x".into())],
    };
    assert!(table.page_filtered(0, 10, None, &bad).is_err());
}

#[test]
fn cached_views_are_per_table_and_lru_bounded() {
    let table = sample();
    let other = sample();
    let order = Some(Order {
        column: 1,
        descending: false,
    });
    let filter = |v: &str| TableFilter {
        query: Some(v.into()),
        ..Default::default()
    };
    let first = table.resolve_indices(order, &filter("a")).unwrap();
    for value in ["b", "1", "3"] {
        table.resolve_indices(order, &filter(value)).unwrap();
    }
    let hit = table.resolve_indices(order, &filter("a")).unwrap();
    assert_eq!(first.values().as_ptr(), hit.values().as_ptr());
    table.resolve_indices(order, &filter("2")).unwrap();
    let mut cache = table.views.lock().unwrap();
    assert_eq!(cache.entries.len(), MAX_CACHED_VIEWS);
    assert!(cache.get(order, &filter("b")).is_none());
    assert!(cache.get(None, &filter("a")).is_none());
    assert!(cache.get(order, &filter("a")).is_some());
    assert!(other.views.lock().unwrap().entries.is_empty());
    assert_eq!(
        cache.bytes,
        cache.entries.iter().map(|v| v.bytes).sum::<usize>()
    );
    let oversized = UInt32Array::from(vec![0u32; MAX_VIEW_BYTES / size_of::<u32>() + 1]);
    cache.insert(None, &filter("oversized"), &oversized);
    assert!(cache.get(None, &filter("oversized")).is_none());
    assert!(cache.bytes <= MAX_VIEW_BYTES);
}

#[test]
fn csv_emits_complete_records_and_a_single_header_across_chunks() {
    let first = "x".repeat(CSV_TARGET_BYTES);
    let batch = RecordBatch::try_from_iter([(
        "label",
        Arc::new(StringArray::from(vec![first.as_str(), "a,b"])) as ArrayRef,
    )])
    .unwrap();
    let table = to_table(batch);
    let mut export = table.export_csv(None, &TableFilter::default()).unwrap();
    assert_eq!(
        export.next_chunk().unwrap(),
        format!("label\r\n{first}\r\n").as_bytes()
    );
    assert!(!export.finished());
    assert_eq!(export.next_chunk().unwrap(), b"\"a,b\"\r\n");
    assert!(export.finished());
    assert!(export.next_chunk().unwrap().is_empty());
}

#[test]
fn exports_rfc4180_csv_with_filter_and_sort() {
    let batch = RecordBatch::try_from_iter([
        (
            "label",
            Arc::new(StringArray::from(vec![
                Some("hello, \"world\""),
                Some("line1\nline2"),
                None,
            ])) as ArrayRef,
        ),
        (
            "amount",
            Arc::new(Int64Array::from(vec![Some(10), Some(30), Some(20)])) as ArrayRef,
        ),
    ])
    .unwrap();
    let table = to_table(batch);
    let csv = String::from_utf8(
        table
            .export_csv(
                Some(Order {
                    column: 1,
                    descending: true,
                }),
                &TableFilter::default(),
            )
            .unwrap()
            .collect_bytes()
            .unwrap(),
    )
    .unwrap();
    assert_eq!(
        csv,
        "label,amount\r\n\"line1\nline2\",30\r\n,20\r\n\"hello, \"\"world\"\"\",10\r\n"
    );
}

#[test]
fn xlsx_stream_splits_a_single_wide_row_without_splitting_an_xml_cell() {
    let value = "\"".repeat(XLSX_MAX_TEXT);
    let values = Arc::new(StringArray::from(vec![value.as_str()])) as ArrayRef;
    let batch =
        RecordBatch::try_from_iter((0..8).map(|i| (format!("c{i}"), values.clone()))).unwrap();
    let mut export = to_table(batch)
        .export_xlsx(None, &TableFilter::default())
        .unwrap();
    let mut output = Vec::new();
    let mut chunks = 0;
    while !export.finished() {
        let bytes = export.next_chunk().unwrap();
        assert!(!bytes.is_empty());
        assert!(bytes.len() <= XLSX_TARGET_BYTES + 6 * XLSX_MAX_TEXT + 8192);
        if chunks == 0 {
            assert_eq!(export.offset, 0);
            assert!(!export.finished());
        }
        output.extend(bytes);
        chunks += 1;
    }
    assert!(export.next_chunk().unwrap().is_empty());
    assert!(chunks >= 8);
    let text = unzip_sheet_xml(&output);
    assert_eq!(text.matches(r#"<row r="2">"#).count(), 1);
    assert_eq!(text.matches("&quot;").count(), 8 * XLSX_MAX_TEXT);
    assert_eq!(text.matches("</worksheet>").count(), 1);
}

#[test]
fn xlsx_empty_view_does_not_finish_before_all_header_chunks() {
    let values = Arc::new(Int32Array::from(Vec::<i32>::new())) as ArrayRef;
    let batch = RecordBatch::try_from_iter(
        (0..100).map(|i| (format!("{}-{i}", "x".repeat(4096)), values.clone())),
    )
    .unwrap();
    let mut export = to_table(batch)
        .export_xlsx(None, &TableFilter::default())
        .unwrap();
    assert_eq!(export.rows(), 0);
    let mut bytes = export.next_chunk().unwrap();
    assert!(!export.finished());
    bytes.extend(export.collect_bytes().unwrap());
    let text = unzip_sheet_xml(&bytes);
    assert_eq!(text.matches(r#"s="1" t="inlineStr""#).count(), 100);
    assert!(text.contains(r#"<dimension ref="A1:CV1"/>"#));
    assert!(text.contains("</sheetData></worksheet>"));
}

#[test]
fn xlsx_checks_excel_limits_before_streaming_only_the_selected_view() {
    let filter = TableFilter::default();
    for rows in [XLSX_MAX_ROWS - 1, XLSX_MAX_ROWS] {
        let batch = RecordBatch::try_from_iter([(
            "x",
            Arc::new(arrow_array::NullArray::new(rows)) as ArrayRef,
        )])
        .unwrap();
        assert_eq!(
            to_table(batch).export_xlsx(None, &filter).is_ok(),
            rows < XLSX_MAX_ROWS
        );
    }
    assert_eq!(xlsx_col_name(XLSX_MAX_COLS - 1), "XFD");
    let empty = Arc::new(Int32Array::from(Vec::<i32>::new())) as ArrayRef;
    let too_wide = RecordBatch::try_from_iter(
        (0..=XLSX_MAX_COLS).map(|i| (format!("col_{i}"), empty.clone())),
    )
    .unwrap();
    assert!(to_table(too_wide).export_xlsx(None, &filter).is_err());
    let too_long = "🧪".repeat(16_384);
    let header = RecordBatch::try_from_iter([(too_long.as_str(), empty)]).unwrap();
    assert!(to_table(header).export_xlsx(None, &filter).is_err());
    let mut strings = vec!["ok"; 1200];
    strings.push(too_long.as_str());
    let table = to_table(
        RecordBatch::try_from_iter([("x", Arc::new(StringArray::from(strings)) as ArrayRef)])
            .unwrap(),
    );
    assert!(
        table
            .export_xlsx(None, &filter)
            .err()
            .unwrap()
            .to_string()
            .contains("A1202")
    );
    let ok = TableFilter {
        query: Some("ok".into()),
        column_filters: vec![],
    };
    assert_eq!(table.export_xlsx(None, &ok).unwrap().rows(), 1200);
}

#[test]
fn xlsx_zip64_uses_the_absolute_directory_offset_and_incremental_crc() {
    let crc = crc32_update(crc32_update(0, b"1234"), b"56789");
    assert_eq!(crc, 0xcbf4_3926);
    let mut zip = WorksheetZip::new(false);
    let _prefix = zip.emit(b"start".to_vec(), false);
    // Simulate the byte counter after crossing the ZIP32 boundary, without
    // allocating or hashing a multi-GiB file in this unit test.
    zip.compressed_size = u64::from(u32::MAX) + 37;
    zip.size = u64::from(u32::MAX) + 100;
    let offset = zip.data_offset + zip.compressed_size + 24;
    let mut tail = Vec::new();
    zip.finish(&mut tail);
    assert_eq!(&tail[0..4], b"PK\x07\x08");
    assert_eq!(&tail[8..16], &zip.compressed_size.to_le_bytes());
    assert_eq!(&tail[16..24], &zip.size.to_le_bytes());
    let record = tail.len() - 22 - 20 - 56;
    assert_eq!(&tail[record..record + 4], b"PK\x06\x06");
    assert_eq!(&tail[record + 48..record + 56], &offset.to_le_bytes());
    assert_eq!(&tail[record + 56..record + 60], b"PK\x06\x07");
    assert_eq!(
        &tail[record + 64..record + 72],
        &(offset + zip.directory.len() as u64).to_le_bytes()
    );
    assert_eq!(
        &tail[tail.len() - 6..tail.len() - 2],
        &u32::MAX.to_le_bytes()
    );
}

#[test]
fn xlsx_encodes_control_characters_instead_of_dropping_data() {
    let mut out = String::new();
    write_xml_text_elem(&mut out, "a\r\nb\tc\u{000B}d_x0042_");
    assert_eq!(
        out,
        "<t xml:space=\"preserve\">a&#13;\nb\tc_x000B_d_x005F_x0042_</t>"
    );
}

#[test]
fn exports_valid_xlsx_zip_with_frozen_header_and_typed_cells() {
    let batch = RecordBatch::try_from_iter([
        (
            "name",
            Arc::new(StringArray::from(vec![Some("A & B <1>"), None])) as ArrayRef,
        ),
        (
            "score",
            Arc::new(Float64Array::from(vec![Some(42.5), Some(f64::NAN)])) as ArrayRef,
        ),
        (
            "ok",
            Arc::new(BooleanArray::from(vec![Some(true), Some(false)])) as ArrayRef,
        ),
    ])
    .unwrap();
    let table = to_table(batch);
    let bytes = table
        .export_xlsx(None, &TableFilter::default())
        .unwrap()
        .collect_bytes()
        .unwrap();
    // ZIP magic header PK\x03\x04 and EOCD PK\x05\x06 present.
    assert_eq!(&bytes[..4], b"PK\x03\x04");
    assert!(bytes.windows(4).any(|w| w == b"PK\x05\x06"));
    let text = String::from_utf8_lossy(&bytes);
    assert!(text.contains("xl/worksheets/sheet1.xml"));
    assert!(text.contains("xl/styles.xml"));
    let sheet = unzip_sheet_xml(&bytes);
    assert!(sheet.contains(r#"state="frozen""#));
    assert!(sheet.contains("A &amp; B &lt;1&gt;"));
    assert!(sheet.contains(r#"<c r="B2"><v>42.5</v></c>"#));
    assert!(sheet.contains(r#"<c r="C2" t="b"><v>1</v></c>"#));
    assert!(sheet.contains(r#"<c r="C3" t="b"><v>0</v></c>"#));
    assert_eq!(xlsx_col_name(0), "A");
    assert_eq!(xlsx_col_name(25), "Z");
    assert_eq!(xlsx_col_name(26), "AA");
    assert_eq!(xlsx_col_name(52), "BA");
}

#[test]
fn exports_arrow_ipc_stream_in_morsels_including_empty_and_filtered_views() {
    // 1. Multi-morsel export across the ARROW_MORSEL_ROWS boundary
    let total = ARROW_MORSEL_ROWS + 7;
    let ids: Vec<i32> = (0..total as i32).collect();
    let batch =
        RecordBatch::try_from_iter([("id", Arc::new(Int32Array::from(ids)) as ArrayRef)]).unwrap();
    let big = to_table(batch);
    let mut export = big
        .export_arrow_stream(None, &TableFilter::default())
        .unwrap();
    assert_eq!(export.rows(), total);
    assert_eq!(export.morsels(), 2);
    let mut ipc = export.next_chunk().unwrap();
    assert!(!export.finished());
    ipc.extend(export.next_chunk().unwrap());
    assert!(export.finished());
    let reader = StreamReader::try_new(Cursor::new(ipc), None).unwrap();
    let batches: Vec<RecordBatch> = reader.collect::<Result<_, _>>().unwrap();
    assert_eq!(batches.len(), 2);
    assert_eq!(batches[0].num_rows(), ARROW_MORSEL_ROWS);
    assert_eq!(batches[1].num_rows(), 7);

    // 2. Empty filtered result produces a valid schema-only Arrow IPC stream
    let empty_filter = TableFilter {
        query: Some("no-such-match".into()),
        column_filters: vec![],
    };
    let empty = big.export_arrow_stream(None, &empty_filter).unwrap();
    assert_eq!(empty.rows(), 0);
    assert_eq!(empty.morsels(), 0);
    let empty_ipc = empty.collect_bytes().unwrap();
    let empty_reader = StreamReader::try_new(Cursor::new(empty_ipc), None).unwrap();
    assert_eq!(empty_reader.schema().fields().len(), 1);
    assert_eq!(empty_reader.schema().field(0).name(), "id");
    let empty_batches: Vec<RecordBatch> = empty_reader.collect::<Result<_, _>>().unwrap();
    assert!(empty_batches.is_empty());
}

#[test]
fn dictionary_float32_filters_numerically_like_native_float32() {
    use arrow_array::DictionaryArray;
    use arrow_array::Float32Array;
    use arrow_array::types::Int32Type;
    let keys = Int32Array::from(vec![Some(0), Some(1), Some(2), None]);
    let vals = Arc::new(Float32Array::from(vec![0.1_f32, 0.25_f32, 0.5_f32])) as ArrayRef;
    let dict = Arc::new(DictionaryArray::<Int32Type>::try_new(keys, vals).unwrap()) as ArrayRef;
    let native = Arc::new(Float32Array::from(vec![
        Some(0.1_f32),
        Some(0.25_f32),
        Some(0.5_f32),
        None,
    ])) as ArrayRef;
    let batch = RecordBatch::try_from_iter([("d", dict), ("f", native)]).unwrap();
    let table = to_table(batch);
    let eq_dict = table
        .page_filtered(
            0,
            10,
            None,
            &TableFilter {
                query: None,
                column_filters: vec![(0, "=0.1".into())],
            },
        )
        .unwrap();
    let eq_native = table
        .page_filtered(
            0,
            10,
            None,
            &TableFilter {
                query: None,
                column_filters: vec![(1, "=0.1".into())],
            },
        )
        .unwrap();
    assert_eq!(eq_dict.total, 1);
    assert_eq!(eq_dict.total, eq_native.total);
    let gt_dict = table
        .page_filtered(
            0,
            10,
            None,
            &TableFilter {
                query: None,
                column_filters: vec![(0, ">0.2".into())],
            },
        )
        .unwrap();
    assert_eq!(gt_dict.total, 2);
}

#[test]
fn single_column_csv_quotes_empty_and_null_rows() {
    let batch = RecordBatch::try_from_iter([(
        "only",
        Arc::new(StringArray::from(vec![
            Some("a"),
            Some(""),
            None,
            Some("b"),
        ])) as ArrayRef,
    )])
    .unwrap();
    let table = to_table(batch);
    let csv_bytes = table
        .export_csv(None, &TableFilter::default())
        .unwrap()
        .collect_bytes()
        .unwrap();
    let csv = String::from_utf8(csv_bytes).unwrap();
    assert_eq!(csv, "only\r\na\r\n\"\"\r\n\"\"\r\nb\r\n");
}

#[test]
fn memory_metrics_deduplicate_shared_ipc_buffers_and_account_for_dicts_views_and_parents() {
    use crate::session::Session;
    use arrow_array::DictionaryArray;
    use arrow_array::types::Int32Type;

    let rows = 10_000usize;
    let expected_logical = rows * 8 * size_of::<i32>();

    // 1. Single-batch IPC stream: all 8 columns slice one shared IPC buffer.
    let values: Vec<i32> = (0..rows as i32).collect();
    let single_batch = RecordBatch::try_from_iter((0..8).map(|i| {
        (
            format!("c{i}"),
            Arc::new(Int32Array::from(values.clone())) as ArrayRef,
        )
    }))
    .unwrap();
    let shared = Arc::new(to_table(single_batch));
    assert_eq!(shared.logical_bytes(), expected_logical);
    assert!(shared.approx_bytes() >= expected_logical);
    assert!(shared.approx_bytes() < expected_logical * 2);

    // 2. Multi-batch concatenated IPC stream: concat_batches allocates distinct buffers per column.
    let half = rows / 2;
    let b1 = RecordBatch::try_from_iter((0..8).map(|i| {
        (
            format!("c{i}"),
            Arc::new(Int32Array::from((0..half as i32).collect::<Vec<_>>())) as ArrayRef,
        )
    }))
    .unwrap();
    let b2 = RecordBatch::try_from_iter((0..8).map(|i| {
        (
            format!("c{i}"),
            Arc::new(Int32Array::from(
                (half as i32..rows as i32).collect::<Vec<_>>(),
            )) as ArrayRef,
        )
    }))
    .unwrap();
    let mut concat_ipc = Vec::new();
    {
        let mut writer = StreamWriter::try_new(&mut concat_ipc, &b1.schema()).unwrap();
        writer.write(&b1).unwrap();
        writer.write(&b2).unwrap();
        writer.finish().unwrap();
    }
    let unshared = Table::from_ipc(concat_ipc).unwrap();
    assert_eq!(unshared.logical_bytes(), expected_logical);
    assert!(unshared.approx_bytes() >= expected_logical);
    assert!(unshared.approx_bytes() < expected_logical * 2);

    // 3. Cached sort view adds its UInt32Array index without altering logical table bytes.
    let before_view = shared.approx_bytes();
    shared
        .page(
            0,
            10,
            Some(Order {
                column: 0,
                descending: true,
            }),
        )
        .unwrap();
    let after_view = shared.approx_bytes();
    assert!(after_view >= before_view + rows * size_of::<u32>());
    assert_eq!(shared.logical_bytes(), expected_logical);

    // 4. Dictionary + nulls: keys, validity bitmap and dictionary values are all accounted for.
    let dict_keys = Int32Array::from(
        (0..rows as i32)
            .map(|i| if i % 5 == 0 { None } else { Some(i % 4) })
            .collect::<Vec<_>>(),
    );
    let dict_vals = Arc::new(StringArray::from(vec![
        "alpha-0000",
        "beta-1111",
        "gamma-2222",
        "delta-3333",
    ])) as ArrayRef;
    let dict =
        Arc::new(DictionaryArray::<Int32Type>::try_new(dict_keys, dict_vals).unwrap()) as ArrayRef;
    let dict_batch = RecordBatch::try_from_iter([("label", dict)]).unwrap();
    let dict_table = Arc::new(to_table(dict_batch));
    let min_dict_logical = rows * size_of::<i32>() + rows.div_ceil(8) + 40;
    assert!(dict_table.logical_bytes() >= min_dict_logical);
    assert!(dict_table.approx_bytes() >= dict_table.logical_bytes());

    // 5. Projection keeps parent accounted in Session without duplicating shared allocations.
    let positions: Vec<u8> = (0u32..500u32).flat_map(|i| i.to_le_bytes()).collect();
    let projected = shared.project("root".into(), &positions).unwrap();
    let mut session = Session::new();
    session.add_table("proj".into(), projected.clone());
    assert_eq!(
        session.table_bytes(),
        shared.approx_bytes() + projected.approx_bytes()
    );
    assert_eq!(
        session.table_logical_bytes(),
        shared.logical_bytes() + projected.logical_bytes()
    );

    // 6. Variadic Utf8View columns in one IPC batch do not inflate logical or physical bytes.
    let long_str = "long-variadic-string-payload-0123456789";
    let view_rows = 2_000usize;
    let base_strings = StringArray::from(vec![long_str; view_rows]);
    let view_batch = RecordBatch::try_from_iter((0..4).map(|i| {
        (
            format!("v{i}"),
            Arc::new(StringViewArray::from(&base_strings)) as ArrayRef,
        )
    }))
    .unwrap();
    let view_table = to_table(view_batch);
    let expected_view_logical = 4 * (view_rows * 16 + view_rows * long_str.len());
    assert!(view_table.logical_bytes() >= expected_view_logical);
    assert!(view_table.logical_bytes() < expected_view_logical * 2);
    assert!(view_table.approx_bytes() >= view_table.logical_bytes());
    assert!(view_table.approx_bytes() < expected_view_logical * 2);
}

#[test]
fn tilde_escape_matches_literal_operator_prefixes() {
    assert_eq!(split_predicate("~>=10"), ("", ">=10"));
    assert_eq!(split_predicate("~~abc"), ("", "~abc"));
    assert_eq!(split_predicate(">=10"), (">=", "10"));
    let vals = Arc::new(StringArray::from(vec![">=10", "20", "~abc"])) as ArrayRef;
    let batch = RecordBatch::try_from_iter([("code", vals)]).unwrap();
    let table = to_table(batch);
    let filter = TableFilter {
        query: None,
        column_filters: vec![(0, "~>=10".into())],
    };
    let page = table.page_filtered(0, 10, None, &filter).unwrap();
    assert_eq!(page.total, 1);
    assert_eq!(page.rows[0][0], ">=10");
}

#[test]
fn csv_safe_formulas_and_xlsx_native_excel_types() {
    let formulas = Arc::new(StringArray::from(vec![
        "=1+1", "+cmd", "-2+3", "@SUM(A1)", "\t=x", "plain",
    ])) as ArrayRef;
    let dates = Arc::new(Date32Array::from(vec![
        Some(20_587),  // 2026-05-14
        Some(-43_664), // 1850-06-15
        Some(0),       // 1970-01-01
        None,
        Some(20_587),
        Some(20_587),
    ])) as ArrayRef;
    let batch = RecordBatch::try_from_iter([("f", formulas), ("d", dates)]).unwrap();
    let table = to_table(batch);

    let safe_csv = String::from_utf8(
        table
            .export_csv(None, &TableFilter::default())
            .unwrap()
            .with_safe_formulas(true)
            .collect_bytes()
            .unwrap(),
    )
    .unwrap();
    assert!(safe_csv.contains("'=1+1"));
    assert!(safe_csv.contains("'+cmd"));
    assert!(safe_csv.contains("'-2+3"));
    assert!(safe_csv.contains("'@SUM(A1)"));
    assert!(safe_csv.contains("'\t=x"));
    assert!(safe_csv.contains("\nplain,"));

    let native_xlsx = table
        .export_xlsx_with_options(None, &TableFilter::default(), true)
        .unwrap()
        .collect_bytes()
        .unwrap();
    let xml = unzip_sheet_xml(&native_xlsx);
    assert!(xml.contains(r#"s="2"><v>46156</v>"#));
    assert!(xml.contains("1850-06-15"));
}
