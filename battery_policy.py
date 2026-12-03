"""Read-only Android battery parsing and migration policy."""

def parse_battery(fields):
    level = int(fields["level"])
    scale = int(fields.get("scale", 100))
    if scale <= 0 or not 0 <= level <= scale:
        raise ValueError("Invalid Android battery reading")
    percent = level * 100 // scale
    powered = any(fields.get(k, "").lower() == "true" for k in (
        "ac powered", "usb powered", "wireless powered", "dock powered"))
    status = fields.get("status", "")
    power = "Charging" if status == "2" else "Fully charged" if status == "5" else "External power connected" if powered else "Not charging"
    try:
        temperature = int(fields["temperature"]) / 10
    except (KeyError, ValueError):
        temperature = None
    return {"level": percent, "power": power, "temperature": temperature}

def start_policy(level):
    if not 0 <= level <= 100:
        raise ValueError("Invalid battery percentage")
    return "block" if level <= 10 else "warn" if level < 50 else "ready"
