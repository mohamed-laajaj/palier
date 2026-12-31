//! Arrow column readers, typed display formatting, and text/numeric search predicates.

use std::cmp::Ordering;
use std::fmt::Write as _;

use arrow_array::cast::AsArray;
use arrow_array::{
    Array, ArrayRef, BooleanArray, Float32Array, Float64Array, Int8Array, Int16Array, Int32Array,
    Int64Array, LargeStringArray, StringArray, StringViewArray, TimestampNanosecondArray,
    UInt8Array, UInt16Array, UInt32Array, UInt64Array,
};
use arrow_cast::display::{ArrayFormatter, FormatOptions};
use arrow_schema::{ArrowError, DataType};
use serde_json::{Number, Value};

use super::export::write_xml_text_elem;

pub(super) struct Needle {
    lower: String,
    is_ascii: bool,
}

impl Needle {
    pub(super) fn new(raw: &str) -> Self {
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
pub(super) enum CmpOp {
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
pub(super) struct Decimal<'a> {
    sign: i8,
    point: i64,
    whole: &'a str,
    fraction: &'a str,
}

impl<'a> Decimal<'a> {
    pub(super) fn postgres(value: &'a str) -> Result<Self, ArrowError> {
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

    pub(super) fn parse(input: &'a str) -> Option<Self> {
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

    pub(super) fn cmp(&self, rhs: &Decimal<'_>) -> Ordering {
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

pub(super) fn split_predicate(raw: &str) -> (&str, &str) {
    let s = raw.trim();
    [">=", "<=", ">", "<", "="]
        .into_iter()
        .find_map(|op| s.strip_prefix(op).map(|v| (op, v.trim())))
        .unwrap_or(("", s))
}

pub(super) enum ColPredicate<'a> {
    Integer(CmpOp, i128),
    Decimal(CmpOp, Decimal<'a>),
    Float(CmpOp, f64),
    Exact(Needle),
    Contains(Needle),
    Never,
}

impl<'a> ColPredicate<'a> {
    pub(super) fn parse(prefix: &str, value: &'a str, dtype: &DataType, numeric_text: bool) -> Option<Self> {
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
    pub(super) fn matches(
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

pub(super) enum ColumnReader<'a> {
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
    FormattedFloat(ArrayFormatter<'a>),
    FormattedText(ArrayFormatter<'a>),
    DuckTimestamp(&'a TimestampNanosecondArray, ArrayFormatter<'a>),
    FallbackError(String),
}

impl<'a> ColumnReader<'a> {
    pub(super) fn from_field(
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
            _ => match ArrayFormatter::try_new(array, options) {
                Ok(fmt) => Self::FormattedText(fmt),
                Err(e) => Self::FallbackError(format!("<format error: {e}>")),
            },
        }
    }

    #[inline]
    pub(super) fn cell(&self, is_null: bool, row: usize) -> Value {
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
            Self::FormattedText(fmt) => Value::String(fmt.value(row).to_string()),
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
    pub(super) fn integer(&self, row: usize) -> Option<i128> {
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
    pub(super) fn write_text(&self, row: usize, buf: &mut String) {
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
            Self::FormattedFloat(fmt) | Self::FormattedText(fmt) => {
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
    pub(super) fn contains_needle(&self, row: usize, needle: &Needle, scratch: &mut String) -> bool {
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
    pub(super) fn write_xlsx_cell(
        &self,
        row: usize,
        col: &str,
        excel_row: usize,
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
                    vals.write_xlsx_cell(idx, col, excel_row, scratch, out);
                }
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

