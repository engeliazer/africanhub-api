"""Device fingerprint extraction for the material list."""

import sys
import types
import unittest


def _load_fingerprint_module():
    """Import the service without opening a database connection."""
    sqlalchemy_exc = types.ModuleType("sqlalchemy.exc")
    sqlalchemy_exc.IntegrityError = type("IntegrityError", (Exception,), {})
    sqlalchemy_orm = types.ModuleType("sqlalchemy.orm")
    sqlalchemy_orm.Session = object
    sys.modules.setdefault("sqlalchemy", types.ModuleType("sqlalchemy"))
    sys.modules.setdefault("sqlalchemy.exc", sqlalchemy_exc)
    sys.modules.setdefault("sqlalchemy.orm", sqlalchemy_orm)

    models = types.ModuleType("auth.models.models")
    models.UserDevice = object
    schemas = types.ModuleType("auth.models.schemas")
    schemas.UserDeviceCreate = object
    sys.modules.setdefault("auth.models.models", models)
    sys.modules.setdefault("auth.models.schemas", schemas)

    from auth.services.device_fingerprint_service import (
        extract_device_fields,
        parse_device_fingerprint_from_request,
    )

    return extract_device_fields, parse_device_fingerprint_from_request


extract_device_fields, parse_device_fingerprint_from_request = _load_fingerprint_module()


class _Request:
    def __init__(self, method, body, is_json=True):
        self.method = method
        self.is_json = is_json
        self._body = body

    def get_json(self, silent=True):
        return self._body


class ParseDeviceFingerprintTest(unittest.TestCase):
    def test_post_json_object_is_returned(self):
        fingerprint = {"visitorId": "abc", "components": {}}
        request = _Request("POST", {"device_fingerprint": fingerprint})
        self.assertEqual(parse_device_fingerprint_from_request(request), fingerprint)

    def test_get_is_ignored(self):
        request = _Request("GET", {"device_fingerprint": {"visitorId": "abc"}})
        self.assertIsNone(parse_device_fingerprint_from_request(request))

    def test_json_string_is_not_parsed(self):
        raw = '{"visitorId": "abc"}'
        request = _Request("POST", {"device_fingerprint": raw})
        self.assertEqual(parse_device_fingerprint_from_request(request), raw)

    def test_form_body_is_ignored(self):
        request = _Request(
            "POST",
            {"device_fingerprint": {"visitorId": "abc"}},
            is_json=False,
        )
        self.assertIsNone(parse_device_fingerprint_from_request(request))


class ExtractDeviceFieldsTest(unittest.TestCase):
    def test_missing_details_are_unknown_or_empty(self):
        fields = extract_device_fields({"visitorId": "abc"})
        self.assertEqual(fields["browser_name"], "unknown")
        self.assertEqual(fields["browser_version"], "unknown")
        self.assertEqual(fields["os_name"], "unknown")
        self.assertEqual(fields["os_version"], "unknown")
        self.assertEqual(fields["hardware_info"], {})
        self.assertIsNone(fields["security_fingerprints"]["canvas"]["text"])
        self.assertIsNone(fields["security_fingerprints"]["audio"]["value"])

    def test_shaped_components_are_stored_as_sent(self):
        fields = extract_device_fields({
            "visitorId": "abc",
            "components": {
                "browser_info": {"name": "Chrome", "version": "120.0"},
                "os_info": {"name": "Windows", "version": "10"},
                "hardware_info": {"screenResolution": "1920x1080"},
                "canvas": {"value": {"text": "t", "geometry": "g", "winding": True}},
                "audio": {"value": 123.45, "duration": 0.12},
                "vendorFlavors": {"value": ["chrome"]},
            },
        })
        self.assertEqual(fields["browser_name"], "Chrome")
        self.assertEqual(fields["browser_version"], "120.0")
        self.assertEqual(fields["os_name"], "Windows")
        self.assertEqual(fields["os_version"], "10")
        self.assertEqual(fields["hardware_info"], {"screenResolution": "1920x1080"})
        self.assertEqual(fields["security_fingerprints"]["canvas"]["text"], "t")
        self.assertEqual(fields["security_fingerprints"]["audio"]["duration"], 0.12)

    def test_raw_fingerprintjs_components_are_not_invented(self):
        fields = extract_device_fields({
            "visitorId": "abc",
            "components": {
                "vendorFlavors": {"value": ["chrome"]},
                "vendor": {"value": "Google Inc."},
                "platform": {"value": "MacIntel"},
            },
        })
        self.assertEqual(fields["browser_name"], "unknown")
        self.assertEqual(fields["os_name"], "unknown")

    def test_macintel_version_is_rewritten(self):
        fields = extract_device_fields({
            "visitorId": "abc",
            "components": {"os_info": {"name": "MacIntel", "version": "10_15_7"}},
        })
        self.assertEqual(fields["os_name"], "MacIntel")
        self.assertEqual(fields["os_version"], "Macintosh; Intel Mac OS X 10_15_7")

    def test_non_dict_canvas_does_not_fail(self):
        fields = extract_device_fields({
            "visitorId": "abc",
            "components": {"canvas": {"value": "hash"}, "audio": 12},
        })
        self.assertIsNone(fields["security_fingerprints"]["canvas"]["geometry"])
        self.assertIsNone(fields["security_fingerprints"]["audio"]["value"])

    def test_missing_visitor_id_is_rejected(self):
        with self.assertRaises(ValueError):
            extract_device_fields({"components": {}})

    def test_string_fingerprint_fails_on_get(self):
        with self.assertRaises(AttributeError):
            extract_device_fields('{"visitorId": "abc"}')


if __name__ == "__main__":
    unittest.main()
