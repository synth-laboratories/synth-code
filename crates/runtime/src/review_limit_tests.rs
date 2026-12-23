use super::*;
use crate::temper_config::resolve;

#[test]
fn the_nearest_setting_decides_and_is_named() -> Result<()> {
    let shipped = resolve("[temper.limits]\n")?;
    let runtime = shipped.shipped_waiting_wakes();
    assert_eq!(ReviewLimit::resolve(&shipped, None), ReviewLimit { value: runtime, source: LimitSource::Runtime });
    let project = resolve("[temper.limits]\nwaiting_wakes_per_node = 3\n")?;
    assert_eq!(ReviewLimit::resolve(&project, None), ReviewLimit { value: 3, source: LimitSource::Project });
    assert_eq!(ReviewLimit::resolve(&project, Some(20)), ReviewLimit { value: 20, source: LimitSource::Profile });
    // The same number as the runtime's is still the profile's choice.
    assert_eq!(
        ReviewLimit::resolve(&shipped, Some(runtime)),
        ReviewLimit { value: runtime, source: LimitSource::Profile }
    );
    Ok(())
}
