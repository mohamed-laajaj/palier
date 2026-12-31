//! Arrow tables kept in memory: paged, filtered, sorted, and exported directly from Arrow.

use std::cmp::Ordering;
use std::collections::{HashMap, VecDeque};
use std::io::Cursor;
use std::sync::{Arc, Mutex};

use arrow_array::cast::AsArray;
use arrow_array::{Array, ArrayRef, RecordBatch, UInt32Array};
use arrow_cast::display::FormatOptions;
use arrow_ipc::reader::StreamReader;
use arrow_ipc::writer::StreamWriter;
use arrow_ord::sort::{SortOptions, sort_to_indices};
use arrow_schema::{ArrowError, DataType};
use arrow_select::concat::concat_batches;
use arrow_select::take::{take, take_record_batch};
use serde::{Deserialize, Serialize};
use serde_json::Value;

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
pub(self) const CSV_TARGET_BYTES: usize = 128 << 10;
pub(self) const XLSX_TARGET_BYTES: usize = 128 << 10;
pub(self) const XLSX_MAX_ROWS: usize = 1_048_576;
pub(self) const XLSX_MAX_COLS: usize = 16_384;
pub(self) const XLSX_MAX_TEXT: usize = 32_767;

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
        for raw in bytes.chunks_exact(4) {
            let i = u32::from_le_bytes(raw.try_into().unwrap());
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

    pub fn export_xlsx(
        &self,
        order: Option<Order>,
        filter: &TableFilter,
    ) -> Result<TableExport, ArrowError> {
        let mut view = self.export_view(order, filter)?;
        view.encoder = ExportEncoder::Xlsx(XlsxWriter::new(&view)?);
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


mod export;
mod predicates;

pub use export::TableExport;
use export::{ExportEncoder, XlsxWriter};
use predicates::{ColPredicate, ColumnReader, Decimal, Needle, split_predicate};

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

#[cfg(test)]
mod tests;

