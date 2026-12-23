//! Exact arithmetic for figures: checked `i128` ratios, and the numbers people write.
//!
//! Nothing here rounds before a comparison. A result that does not fit is a fault, never a
//! wrapped or approximate value.

use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum ArithmeticFault {
    DivisionByZero,
    Overflow,
}

type Exact<T> = std::result::Result<T, ArithmeticFault>;

/// A number in lowest terms with a positive denominator. Journaled as `"3/4"`.
#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(into = "String", try_from = "String")]
pub(super) struct Ratio {
    numerator: i128,
    denominator: i128,
}

impl Ratio {
    pub(super) const fn integer(value: i128) -> Self {
        Self { numerator: value, denominator: 1 }
    }

    pub(super) fn new(numerator: i128, denominator: i128) -> Exact<Self> {
        if denominator == 0 {
            return Err(ArithmeticFault::DivisionByZero);
        }
        let shared = fit(gcd(numerator.unsigned_abs(), denominator.unsigned_abs()))?;
        let (numerator, denominator) = (numerator / shared, denominator / shared);
        if denominator > 0 {
            return Ok(Self { numerator, denominator });
        }
        Ok(Self { numerator: some(numerator.checked_neg())?, denominator: some(denominator.checked_neg())? })
    }

    pub(super) fn add(self, other: Self) -> Exact<Self> {
        let left = some(self.numerator.checked_mul(other.denominator))?;
        let right = some(other.numerator.checked_mul(self.denominator))?;
        Self::new(some(left.checked_add(right))?, some(self.denominator.checked_mul(other.denominator))?)
    }

    pub(super) fn subtract(self, other: Self) -> Exact<Self> {
        self.add(Self { numerator: some(other.numerator.checked_neg())?, ..other })
    }

    pub(super) fn multiply(self, other: Self) -> Exact<Self> {
        Self::new(
            some(self.numerator.checked_mul(other.numerator))?,
            some(self.denominator.checked_mul(other.denominator))?,
        )
    }

    pub(super) fn divide(self, other: Self) -> Exact<Self> {
        Self::new(
            some(self.numerator.checked_mul(other.denominator))?,
            some(self.denominator.checked_mul(other.numerator))?,
        )
    }

    /// Whether `self` is within half a unit of `decimals` places of `other`: the exact value may
    /// be written that way at that precision, whichever way a tie is rounded.
    fn rounds_to(self, other: Self, places: i128) -> Exact<bool> {
        let gap = self.subtract(other)?;
        let doubled = gap.multiply(Self::integer(some(places.checked_mul(2))?))?;
        Ok(doubled.numerator.unsigned_abs() <= doubled.denominator.unsigned_abs())
    }

    /// `self` with `decimals` places, ties away from zero, and whether nothing was cut.
    fn fixed(self, decimals: u32) -> Exact<(String, bool)> {
        let scaled = some(self.numerator.checked_mul(power(decimals)?))?;
        let (whole, rest) = (scaled / self.denominator, scaled % self.denominator);
        let up = some(rest.unsigned_abs().checked_mul(2))? >= self.denominator.unsigned_abs();
        let digits = whole.unsigned_abs() + u128::from(up);
        let sign = if self.numerator < 0 && digits > 0 { "-" } else { "" };
        let split = power(decimals)?.unsigned_abs();
        let text = if decimals == 0 {
            format!("{sign}{digits}")
        } else {
            format!("{sign}{}.{:0width$}", digits / split, digits % split, width = decimals as usize)
        };
        Ok((text, rest == 0))
    }
}

impl From<Ratio> for String {
    fn from(value: Ratio) -> Self {
        format!("{}/{}", value.numerator, value.denominator)
    }
}

impl TryFrom<String> for Ratio {
    type Error = &'static str;

    fn try_from(text: String) -> std::result::Result<Self, Self::Error> {
        let (numerator, denominator) = text.split_once('/').ok_or("figure_ratio_unreadable")?;
        let read = |part: &str| part.parse::<i128>().map_err(|_| "figure_ratio_unreadable");
        Self::new(read(numerator)?, read(denominator)?).map_err(|_| "figure_ratio_unreadable")
    }
}

fn some<T>(value: Option<T>) -> Exact<T> {
    value.ok_or(ArithmeticFault::Overflow)
}

fn fit(value: u128) -> Exact<i128> {
    i128::try_from(value).map_err(|_| ArithmeticFault::Overflow)
}

fn power(decimals: u32) -> Exact<i128> {
    some(10_i128.checked_pow(decimals))
}

/// Never zero: the denominator is not.
const fn gcd(mut left: u128, mut right: u128) -> u128 {
    while right != 0 {
        (left, right) = (right, left % right);
    }
    left
}

/// The unit a number is written in. `75%` and `0.75` are the same ratio.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Unit {
    Plain,
    Percent,
    Points,
}

impl Unit {
    fn split(text: &str) -> (&str, Self) {
        for (mark, unit) in [("%", Self::Percent), ("percentage points", Self::Points), ("pp", Self::Points)] {
            if let Some(number) = text.strip_suffix(mark) {
                return (number.trim_end(), unit);
            }
        }
        (text, Self::Plain)
    }

    const fn scale(self) -> i128 {
        match self {
            Self::Plain => 1,
            Self::Percent | Self::Points => 100,
        }
    }

    const fn mark(self) -> &'static str {
        match self {
            Self::Plain => "",
            Self::Percent => "%",
            Self::Points => " pp",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum WrittenFault {
    NotANumber,
    Overflow,
}

impl From<ArithmeticFault> for WrittenFault {
    fn from(fault: ArithmeticFault) -> Self {
        match fault {
            ArithmeticFault::Overflow => Self::Overflow,
            // No written number has a zero denominator; `Written::parse` builds only powers of ten.
            ArithmeticFault::DivisionByZero => Self::NotANumber,
        }
    }
}

/// A number as someone wrote it: its exact value, and the precision and unit they chose.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) struct Written {
    pub(super) value: Ratio,
    decimals: u32,
    unit: Unit,
}

impl Written {
    /// The whole of `text` as one number: `78.0%`, `-0.5 pp`, `1,250`, `0.75`.
    pub(super) fn parse(text: &str) -> std::result::Result<Self, WrittenFault> {
        let (body, unit) = Unit::split(text.trim());
        let (negative, digits) = match body.strip_prefix(['-', '−']) {
            Some(rest) => (true, rest),
            None => (false, body.strip_prefix('+').unwrap_or(body)),
        };
        let (whole, fraction) = match digits.split_once('.') {
            Some((_, "")) => return Err(WrittenFault::NotANumber),
            Some((whole, fraction)) => (whole, fraction),
            None => (digits, ""),
        };
        let mut joined = ungrouped(whole).ok_or(WrittenFault::NotANumber)?;
        joined.push_str(fraction);
        if !joined.bytes().all(|byte| byte.is_ascii_digit()) {
            return Err(WrittenFault::NotANumber);
        }
        let magnitude = joined.parse::<i128>().map_err(|_| WrittenFault::Overflow)?;
        let decimals = u32::try_from(fraction.len()).map_err(|_| WrittenFault::Overflow)?;
        let denominator = some(power(decimals)?.checked_mul(unit.scale()))?;
        let value = Ratio::new(if negative { -magnitude } else { magnitude }, denominator)?;
        Ok(Self { value, decimals, unit })
    }

    /// A JSON number literal, read from its digits so that `0.1` stays one tenth.
    pub(super) fn json(literal: &str) -> std::result::Result<Ratio, WrittenFault> {
        let Some((mantissa, exponent)) = literal.split_once(['e', 'E']) else {
            return Ok(Self::parse(literal)?.value);
        };
        let exponent = exponent.parse::<i32>().map_err(|_| WrittenFault::NotANumber)?;
        let value = Self::parse(mantissa)?.value;
        let scale = Ratio::integer(power(exponent.unsigned_abs())?);
        Ok(if exponent < 0 { value.divide(scale)? } else { value.multiply(scale)? })
    }

    /// Whether `exact` may be written as this number at the precision it was written with.
    pub(super) fn states(self, exact: Ratio) -> Exact<bool> {
        exact.rounds_to(self.value, some(power(self.decimals)?.checked_mul(self.unit.scale()))?)
    }

    /// `exact` written the way this number is: same unit, same decimals.
    pub(super) fn rewrite(self, exact: Ratio) -> Exact<String> {
        let scaled = exact.multiply(Ratio::integer(self.unit.scale()))?;
        Ok(scaled.fixed(self.decimals)?.0 + self.unit.mark())
    }
}

/// `whole` without its thousands separators, or `None` when the commas are not at thousands.
fn ungrouped(whole: &str) -> Option<String> {
    let mut groups = whole.split(',');
    let first = groups.next().filter(|digits| !digits.is_empty())?;
    let grouped = whole.len() > first.len();
    if grouped && first.len() > 3 {
        return None;
    }
    let mut joined = first.to_owned();
    for group in groups {
        if group.len() != 3 {
            return None;
        }
        joined.push_str(group);
    }
    Some(joined)
}

/// A value for reading: plain and as a percentage, cut at six places when it does not end sooner.
#[derive(Debug, PartialEq, Eq, Serialize)]
pub(super) struct Shown {
    decimal: String,
    percent: String,
    exact: bool,
}

impl Shown {
    const PLACES: u32 = 6;

    pub(super) fn new(value: Ratio) -> Exact<Self> {
        let (decimal, exact) = value.fixed(Self::PLACES)?;
        let (percent, _) = value.multiply(Ratio::integer(Unit::Percent.scale()))?.fixed(Self::PLACES)?;
        Ok(Self { decimal: trimmed(&decimal), percent: trimmed(&percent) + "%", exact })
    }
}

fn trimmed(text: &str) -> String {
    text.trim_end_matches('0').trim_end_matches('.').to_owned()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn exact(text: &str) -> std::result::Result<Ratio, WrittenFault> {
        Ok(Written::parse(text)?.value)
    }

    #[test]
    fn written_numbers_keep_every_digit_and_their_unit() -> std::result::Result<(), WrittenFault> {
        assert_eq!(exact("78.0%")?, Ratio::new(39, 50)?);
        assert_eq!(exact("−0.5 pp")?, Ratio::new(-1, 200)?);
        assert_eq!(exact("+2.5 percentage points")?, exact("2.5%")?);
        assert_eq!(exact("1,250")?, Ratio::integer(1250));
        assert_eq!(Written::json("1.5e-3")?, Ratio::new(3, 2000)?);
        assert_eq!(Written::json("0.1")?, Ratio::new(1, 10)?);
        for text in ["", "%", ".", "5.", "1,25", "1.2.3", "12a", "--1", "+-1", "300,500,20", "NaN", "٣"] {
            assert_eq!(Written::parse(text), Err(WrittenFault::NotANumber), "{text}");
        }
        assert_eq!(Written::parse(&"9".repeat(40)), Err(WrittenFault::Overflow));
        assert_eq!(Written::json("1e400"), Err(WrittenFault::Overflow));
        Ok(())
    }

    #[test]
    fn arithmetic_that_does_not_fit_is_a_fault() {
        let largest = Ratio::integer(i128::MAX);
        assert_eq!(largest.add(Ratio::integer(1)), Err(ArithmeticFault::Overflow));
        assert_eq!(largest.multiply(Ratio::integer(2)), Err(ArithmeticFault::Overflow));
        assert_eq!(Ratio::integer(i128::MIN).subtract(Ratio::integer(i128::MIN)), Err(ArithmeticFault::Overflow));
        assert_eq!(largest.divide(Ratio::integer(0)), Err(ArithmeticFault::DivisionByZero));
    }

    #[test]
    fn a_statement_is_judged_at_the_precision_it_was_written_with() -> std::result::Result<(), WrittenFault> {
        let third = Ratio::new(1, 3)?;
        assert!(Written::parse("33%")?.states(third)? && Written::parse("33.3%")?.states(third)?);
        assert!(!Written::parse("33.4%")?.states(third)? && !Written::parse("0.3334")?.states(third)?);
        // 77.5% is a tie at no decimals; either whole number is a fair way to write it.
        let tie = exact("77.5%")?;
        assert!(Written::parse("77%")?.states(tie)? && Written::parse("78%")?.states(tie)?);
        assert_eq!(Written::parse("78.0%")?.rewrite(exact("0.75")?)?, "75.0%");
        assert_eq!(Written::parse("-0.5 pp")?.rewrite(exact("2.5%")?)?, "2.5 pp");
        assert_eq!(Written::parse("0.1")?.rewrite(Ratio::new(-1, 100)?)?, "0.0");
        Ok(())
    }

    #[test]
    fn shown_values_say_when_they_were_cut() -> std::result::Result<(), WrittenFault> {
        let shown = Shown::new(Ratio::new(31, 40)?)?;
        assert_eq!((shown.decimal.as_str(), shown.percent.as_str(), shown.exact), ("0.775", "77.5%", true));
        let cut = Shown::new(Ratio::new(-2, 3)?)?;
        assert_eq!((cut.decimal.as_str(), cut.percent.as_str(), cut.exact), ("-0.666667", "-66.666667%", false));
        assert_eq!(Shown::new(Ratio::integer(0))?.decimal, "0");
        assert_eq!(Shown::new(Ratio::integer(100))?.decimal, "100");
        Ok(())
    }
}
