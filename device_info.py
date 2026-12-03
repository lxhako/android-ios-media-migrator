"""Read-only device property detection."""
PROPERTIES = {
    "model": ("ro.product.model", "ro.product.vendor.model", "ro.product.system.model"),
    "manufacturer": ("ro.product.manufacturer", "ro.product.vendor.manufacturer"),
    "android": ("ro.build.version.release", "ro.system.build.version.release"),
    "sdk": ("ro.build.version.sdk",),
    "patch": ("ro.build.version.security_patch",),
    "device": ("ro.product.device",),
}

def read_properties(adb, serial):
    result = {}
    errors = []
    for field, names in PROPERTIES.items():
        for name in names:
            try:
                value = adb(serial, "shell", "getprop", name, timeout=5).decode("utf-8", "replace").strip()
                if value and value.lower() not in {"unknown", "null"}:
                    result[field] = value
                    break
            except Exception as exc:
                errors.append(f"{name}: {exc}")
        else:
            errors.append(f"No value returned for {field}")
    if errors:
        result["property_errors"] = errors
    return result
