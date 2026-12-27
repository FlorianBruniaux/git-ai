// TRACE_FRESH_CLAUDE_ffc498b0
// Standalone local traceability fixture: compile with `rustc --test`.

/// Adds each token category exactly once, or returns `None` on overflow.
pub fn checked_token_total(
    uncached_input: u64,
    output: u64,
    cache_read: u64,
    cache_write: u64,
) -> Option<u64> {
    uncached_input
        .checked_add(output)?
        .checked_add(cache_read)?
        .checked_add(cache_write)
}

#[test]
fn normal_total_counts_each_category_once() {
    // Distinct powers of ten expose any omitted or duplicated category.
    assert_eq!(checked_token_total(1, 10, 100, 1_000), Some(1_111));
}

#[test]
fn zero_total_is_zero() {
    assert_eq!(checked_token_total(0, 0, 0, 0), Some(0));
}

#[test]
fn overflow_returns_none() {
    assert_eq!(checked_token_total(u64::MAX, 1, 0, 0), None);
    assert_eq!(checked_token_total(u64::MAX, 0, 1, 0), None);
    assert_eq!(checked_token_total(u64::MAX, 0, 0, 1), None);
}
