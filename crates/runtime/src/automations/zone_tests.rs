use super::*;

fn new_york() -> Result<Zone, ZoneRefusal> {
    Zone::load("America/New_York")
}

fn wall(year: i64, month: u32, day: u32, hour: i64, minute: i64) -> i64 {
    days(year, month, day) * DAY + hour * HOUR + minute * 60
}

#[test]
fn a_reading_names_one_two_or_no_instant() -> Result<(), ZoneRefusal> {
    let zone = new_york()?;
    let noon = wall(2026, 12, 21, 12, 0);
    assert_eq!(zone.instants(noon), Instants::One(noon + 5 * HOUR));
    // 2027-11-07: 1:30 AM happens in daylight and again in standard time.
    let repeated = wall(2027, 11, 7, 1, 30);
    assert_eq!(zone.instants(repeated), Instants::Two(repeated + 4 * HOUR, repeated + 5 * HOUR));
    // 2027-03-14: 2:30 AM never shows; it runs as 3:30 AM daylight.
    let skipped = wall(2027, 3, 14, 2, 30);
    assert_eq!(zone.instants(skipped), Instants::Skipped(skipped + 5 * HOUR));
    Ok(())
}

#[test]
fn the_footer_rule_covers_years_past_the_table() -> Result<(), ZoneRefusal> {
    let zone = new_york()?;
    assert_eq!(zone.utc_offset(wall(2090, 7, 1, 12, 0)), -4 * HOUR);
    assert_eq!(zone.utc_offset(wall(2090, 1, 10, 12, 0)), -5 * HOUR);
    // The south's daylight time spans the new year.
    let sydney = Zone::load("Australia/Sydney")?;
    assert_eq!(sydney.utc_offset(wall(2090, 1, 10, 0, 0)), 11 * HOUR);
    assert_eq!(sydney.utc_offset(wall(2090, 7, 1, 0, 0)), 10 * HOUR);
    // A named-by-number zone without daylight time.
    assert_eq!(Zone::load("Asia/Kolkata")?.utc_offset(wall(2090, 7, 1, 0, 0)), 5 * HOUR + 1_800);
    Ok(())
}

#[test]
fn a_zone_name_never_leaves_the_zone_directory() {
    for name in ["", "../etc/passwd", "/etc/passwd", "America//New_York", "America/.."] {
        assert_eq!(Zone::load(name).err(), Some(ZoneRefusal::NameInvalid), "{name}");
    }
    assert_eq!(Zone::load("Mars/Olympus").err(), Some(ZoneRefusal::Unknown));
}

#[test]
fn the_local_link_names_its_zone() {
    let link = Path::new("/var/db/timezone/zoneinfo/America/New_York");
    assert_eq!(local_name(link).as_deref(), Some("America/New_York"));
    assert_eq!(local_name(Path::new("/etc/somewhere")), None);
}
