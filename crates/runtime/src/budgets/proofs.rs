use super::charge_bytes;

#[kani::proof]
fn byte_charge_preserves_usage_and_saturates_attempted_total() {
    let used: usize = kani::any();
    let incoming: usize = kani::any();
    let limit: usize = kani::any();
    kani::assume(used <= limit);

    let charge = charge_bytes(used, incoming, limit);
    let attempted = used as u128 + incoming as u128;
    let retained = used + charge.accepted;

    assert!(charge.accepted <= incoming);
    assert!(retained <= limit);
    assert_eq!(retained as u128, attempted.min(limit as u128));
    assert_eq!(charge.accepted == incoming, attempted <= limit as u128);
    assert_eq!(charge.attempted as u128, attempted.min(usize::MAX as u128));
}
