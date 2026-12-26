import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from app import mobile_releases


class MobileReleaseValidationTests(unittest.TestCase):
    def test_only_hr_admin_can_manage_releases(self):
        with patch.object(mobile_releases, "_current_user", return_value={"role": "Employee"}):
            with self.assertRaises(HTTPException) as error:
                mobile_releases._require_hr_admin("Bearer token")

        self.assertEqual(error.exception.status_code, 403)

    def test_semver_release_version_is_required(self):
        self.assertEqual(mobile_releases._validate_version(" 1.2.3 "), "1.2.3")
        for value in ("1.2", "latest", "../1.2.3"):
            with self.subTest(value=value), self.assertRaises(HTTPException):
                mobile_releases._validate_version(value)

    def test_apk_manifest_package_and_version_are_validated(self):
        manifest_xml = (
            '<manifest xmlns:android="http://schemas.android.com/apk/res/android" '
            'package="com.hrone.hrms" android:versionName="2.3.4" android:versionCode="23" />'
        ).encode()
        with tempfile.TemporaryDirectory() as directory:
            apk_path = Path(directory) / "app.apk"
            with zipfile.ZipFile(apk_path, "w") as archive:
                archive.writestr("AndroidManifest.xml", b"binary manifest")
                archive.writestr("resources.arsc", b"resources")
                archive.writestr("classes.dex", b"dex")

            parsed_manifest = SimpleNamespace(get_manifest=lambda: manifest_xml)
            with patch.object(mobile_releases.ManifestStruct, "parse", return_value=parsed_manifest), patch.dict(
                "os.environ", {"HRMS_ANDROID_APPLICATION_ID": "com.hrone.hrms"}
            ):
                result = mobile_releases._inspect_apk(apk_path, "2.3.4")
                self.assertEqual(result["package_name"], "com.hrone.hrms")
                self.assertEqual(result["version_code"], 23)

                with self.assertRaises(HTTPException) as error:
                    mobile_releases._inspect_apk(apk_path, "2.3.5")
                self.assertEqual(error.exception.status_code, 422)

    def test_debug_build_is_rejected_with_a_clear_message(self):
        # The debug variant: applicationIdSuffix ".local", versionNameSuffix "-local".
        manifest_xml = (
            '<manifest xmlns:android="http://schemas.android.com/apk/res/android" '
            'package="com.hrone.hrms.local" android:versionName="1.0.0-local" android:versionCode="1">'
            '<application android:debuggable="true" /></manifest>'
        ).encode()
        with tempfile.TemporaryDirectory() as directory:
            apk_path = Path(directory) / "app-debug.apk"
            with zipfile.ZipFile(apk_path, "w") as archive:
                archive.writestr("AndroidManifest.xml", b"binary manifest")
                archive.writestr("resources.arsc", b"resources")
                archive.writestr("classes.dex", b"dex")
            parsed_manifest = SimpleNamespace(get_manifest=lambda: manifest_xml)
            with patch.object(mobile_releases.ManifestStruct, "parse", return_value=parsed_manifest), patch.dict(
                "os.environ", {"HRMS_ANDROID_APPLICATION_ID": "com.hrone.hrms"}
            ):
                with self.assertRaises(HTTPException) as error:
                    mobile_releases._inspect_apk(apk_path, "1.0.1")
        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("debug", error.exception.detail)
        self.assertIn("app-release.apk", error.exception.detail)

    def test_non_apk_zip_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            apk_path = Path(directory) / "not-an-apk.apk"
            with zipfile.ZipFile(apk_path, "w") as archive:
                archive.writestr("readme.txt", "not an APK")
            with self.assertRaises(HTTPException) as error:
                mobile_releases._inspect_apk(apk_path, "1.0.0")

        self.assertEqual(error.exception.status_code, 422)

    def test_application_name_defaults_and_is_validated(self):
        with patch.dict("os.environ", {"HRMS_ANDROID_APP_NAME": "HR One"}):
            self.assertEqual(mobile_releases._validate_app_name(""), "HR One")
        self.assertEqual(mobile_releases._validate_app_name("  HRMS   Mobile "), "HRMS Mobile")
        for value in ("x" * 81, "Bad\x00Name"):
            with self.subTest(value=value[:10]), self.assertRaises(HTTPException) as error:
                mobile_releases._validate_app_name(value)
            self.assertEqual(error.exception.status_code, 422)

    def test_new_release_must_raise_the_android_version_code(self):
        latest = {"version": "1.4.0", "version_code": 14}
        with patch.object(mobile_releases.releases_collection, "find_one", return_value=latest):
            mobile_releases._assert_version_code_increases(15)
            for code in (14, 9):
                with self.subTest(code=code), self.assertRaises(HTTPException) as error:
                    mobile_releases._assert_version_code_increases(code)
                self.assertEqual(error.exception.status_code, 409)
                self.assertIn("installed apps cannot update", error.exception.detail)
        with patch.object(mobile_releases.releases_collection, "find_one", return_value=None):
            mobile_releases._assert_version_code_increases(1)

    def test_release_metadata_includes_application_name(self):
        document = {"_id": "abc", "platform": "android", "version": "1.0.0", "app_name": "HRMS"}
        self.assertEqual(mobile_releases._safe_release_metadata(document)["app_name"], "HRMS")
        self.assertNotIn("file_name", mobile_releases._safe_release_metadata({**document, "file_name": "x.apk"}))


if __name__ == "__main__":
    unittest.main()
