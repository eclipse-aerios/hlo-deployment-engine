"""Validation and spec-only payloads for existing native workload updates.

These helpers never apply CREATE defaults or select infrastructure. The broker
already holds the frontend's effective update; transport snapshots must match it.
"""
import re
from urllib.parse import urlsplit

from app.utils import errors


def validate_update_domain_url(url):
    """Validate an existing UPDATE destination without changing its path."""
    message = "Assigned domain has no valid destination URL"
    if (not isinstance(url, str) or not url
            or any(character.isspace() for character in url)
            or "\x00" in url or "\\" in url or "?" in url or "#" in url):
        raise errors.InvalidArgumentError(message)
    try:
        parsed = urlsplit(url)
        port = parsed.port
        valid = (parsed.scheme in ("http", "https") and parsed.netloc
                 and parsed.hostname and parsed.username is None
                 and parsed.password is None and not parsed.netloc.endswith(":")
                 and (port is None or 1 <= port <= 65535))
    except ValueError as exc:
        raise errors.InvalidArgumentError(message) from exc
    if not valid:
        raise errors.InvalidArgumentError(message)
    return url


def validate_native_image(image):
    """Check reference structure without parsing Helm tags or doing IO."""
    error = "Native image must be a complete container image reference"
    if (not isinstance(image, str) or not image
            or not re.fullmatch(r"[A-Za-z0-9._+:/@\[\]-]+", image)
            or "://" in image or image.count("@") > 1):
        raise errors.InvalidArgumentError(error)
    name_tag, digest_separator, digest = image.partition("@")
    if digest_separator:
        algorithm, separator, encoded = digest.partition(":")
        if (not separator or not re.fullmatch(r"[a-z][a-z0-9_+.-]*", algorithm)
                or not re.fullmatch(r"[a-fA-F0-9]{32,}", encoded)):
            raise errors.InvalidArgumentError(error)
        digest_lengths = {"sha256": 64, "sha384": 96, "sha512": 128}
        if algorithm in digest_lengths and len(encoded) != digest_lengths[algorithm]:
            raise errors.InvalidArgumentError(error)
    if name_tag.rfind(":") > name_tag.rfind("/"):
        name, tag = name_tag.rsplit(":", 1)
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
            raise errors.InvalidArgumentError(error)
    else:
        name = name_tag
    components = name.split("/")
    if not name or any(not component for component in components):
        raise errors.InvalidArgumentError(error)
    if (len(components) > 1 and ("." in components[0] or ":" in components[0]
                                or components[0] == "localhost" or components[0].startswith("["))):
        registry = components.pop(0)
        if registry.startswith("["):
            import ipaddress
            host, bracket, suffix = registry[1:].partition("]")
            try:
                ipaddress.IPv6Address(host)
            except ValueError as exc:
                raise errors.InvalidArgumentError(error) from exc
            if not bracket or (suffix and not suffix.startswith(":")):
                raise errors.InvalidArgumentError(error)
            port = suffix[1:] if suffix else None
        else:
            host, separator, port_value = registry.partition(":")
            if any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", part)
                   for part in host.split(".")):
                raise errors.InvalidArgumentError(error)
            port = port_value if separator else None
        if port is not None and (not port.isascii() or not port.isdigit()
                                 or not 1 <= int(port) <= 65535):
            raise errors.InvalidArgumentError(error)
    if (len(name) > 255 or not components
            or any(not re.fullmatch(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*", component)
                   for component in components)):
        raise errors.InvalidArgumentError(error)
    return image


def native_key_values(entries, *, environment=False):
    """Normalize the existing native string transport without losing order."""
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise errors.InvalidArgumentError("Invalid native key/value configuration")
    result = []
    for entry in entries:
        if hasattr(entry, "model_dump"):
            entry = entry.model_dump()
        if (not isinstance(entry, dict) or not isinstance(entry.get("key"), str)
                or not entry["key"] or "\x00" in entry["key"]
                or (environment and "=" in entry["key"])
                or (entry.get("value") is not None
                    and not isinstance(entry["value"], str))):
            raise errors.InvalidArgumentError("Invalid native key/value configuration")
        result.append({"key": entry["key"], "value": entry.get("value") or ""})
    return result


def classify_workload(component, technology):
    """Classify persisted data using the actual assigned IE technology."""
    workload = component.get("containerType")
    if workload not in (None, "", "Docker", "HelmChart"):
        raise errors.InvalidArgumentError("Unsupported stored workload type for PATCH")
    if workload == "HelmChart":
        if technology != "Kubernetes":
            raise errors.InvalidArgumentError("Helm workloads require a Kubernetes target")
        return "helm"
    image = component.get("containerImage")
    if component.get("containerResource") not in (None, "", image):
        raise errors.InvalidArgumentError("PATCH requires an unambiguous stored native image")
    validate_native_image(image)
    if technology not in ("Docker", "Kubernetes"):
        raise errors.InvalidArgumentError("Unsupported assigned backend for native PATCH")
    if component.get("isJob"):
        raise errors.InvalidArgumentError("Native Job updates are not supported")
    for field in ("exposePorts", "isPrivate", "isJob"):
        value = component.get(field)
        if value is not None and not isinstance(value, bool):
            raise errors.InvalidArgumentError("Invalid stored native runtime flag")
    native_key_values(component.get("envVars"), environment=True)
    native_key_values(component.get("cliArgs"))
    return "docker" if technology == "Docker" else "k8s"


def native_update_spec(allocation, existing, ports=None):
    """Build a native update allowlist after validating the effective snapshot.

    The wire has no change mask. Compare supplied fields to authoritative broker
    data and omit all runtime flags, credentials, networking and placement from
    the LLO PATCH. Nonempty arrays are complete effective replacement arrays.
    """
    if allocation.orchestration_type not in ("ServiceComponentDocker", "ServiceComponentK8s"):
        raise errors.InvalidArgumentError("Unsupported native update orchestration type")
    if existing.get("containerType") not in (None, "", "Docker"):
        raise errors.InvalidArgumentError("PATCH cannot convert Helm workloads to image workloads")
    validate_native_image(existing.get("containerImage"))
    validate_native_image(allocation.image)
    if allocation.image != existing.get("containerImage"):
        raise errors.InvalidArgumentError("Native image differs from the persisted effective update")
    if existing.get("isJob") or allocation.isJob:
        raise errors.InvalidArgumentError("Native Job updates are not supported")
    fields = allocation.model_fields_set
    for field in ("exposePorts", "isPrivate", "isJob"):
        value = existing.get(field)
        if value is not None and not isinstance(value, bool):
            raise errors.InvalidArgumentError("Invalid stored native runtime flag")
        if field in fields and bool(getattr(allocation, field)) != bool(value):
            raise errors.InvalidArgumentError("Native PATCH cannot modify runtime flags")
    for field in ("namespace", "timeout"):
        if field in fields and (getattr(allocation, field) or "") != (existing.get(field) or ""):
            raise errors.InvalidArgumentError("Native PATCH cannot modify namespace or timeout")
    for field in ("repoUsername", "repoPassword"):
        if field not in fields:
            continue
        requested = getattr(allocation, field) or ""
        stored = existing.get(field) or ""
        # Public native wire snapshots omit residual, unused broker credentials.
        if requested != stored and (existing.get("isPrivate") or requested):
            raise errors.InvalidArgumentError("Native PATCH cannot modify registry credentials")
    if "ports" in fields:
        expected = ports if ports is not None else []
        if [entry.model_dump() for entry in allocation.ports] != expected:
            raise errors.InvalidArgumentError("Native PATCH cannot modify ports")
    result = {"image": allocation.image}
    for field in ("envVars", "cliArgs"):
        stored = native_key_values(existing.get(field), environment=field == "envVars")
        supplied = getattr(allocation, field)
        if field in fields:
            if supplied is None:
                raise errors.InvalidArgumentError("Native collection deletion is not supported")
            requested = native_key_values(supplied, environment=field == "envVars")
            if requested != stored:
                raise errors.InvalidArgumentError("Native configuration differs from the persisted effective update")
        else:
            requested = stored
        if requested:
            result[field] = requested
    return result
