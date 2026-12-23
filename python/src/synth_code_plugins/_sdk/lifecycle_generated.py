"""Generated from specs/plugin.ioa.toml by scripts/generate_plugin_lifecycle.py."""

TRANSITIONS = {
    ("active", "degrade"): "degraded",
    ("active", "unmount"): "unmounted",
    ("degraded", "recover"): "active",
    ("degraded", "unmount"): "unmounted",
    ("discovered", "validate"): "validated",
    ("mounted", "activate"): "active",
    ("mounted", "unmount"): "unmounted",
    ("unmounted", "mount"): "mounted",
    ("unmounted", "unmount"): "unmounted",
    ("validated", "mount"): "mounted",
    ("validated", "unmount"): "unmounted",
}
