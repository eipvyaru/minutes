import unittest

from minutes.yandex import YandexDisk


class YandexTests(unittest.TestCase):
    def test_arbitrary_urls_rejected_before_request(self):
        disk = YandexDisk(None, "fixture")
        for value in ("http://127.0.0.1/", "https://evil.example/d/x",
                      "https://user@disk.yandex.ru/d/x", "https://disk.yandex.ru:8443/d/x"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                disk.public_download(value)

    def test_download_target_allowlist(self):
        self.assertEqual(
            YandexDisk._download_url({"href": "https://downloader.disk.yandex.ru/download/x"}),
            "https://downloader.disk.yandex.ru/download/x",
        )
        for value in ("http://downloader.disk.yandex.ru/x", "https://yandex.ru.evil.test/x",
                      "https://127.0.0.1/x"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                YandexDisk._download_url({"href": value})
