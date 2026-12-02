import unittest
from bulk import chunks, remote_stats, remote_hashes, category

class BulkTests(unittest.TestCase):
    def test_chunks(self):
        items = [str(i) for i in range(101)]
        batches = list(chunks(items, count=20))
        self.assertEqual([x for b in batches for x in b], items)
        self.assertTrue(all(len(b) <= 20 for b in batches))

    def test_stats_order(self):
        paths = ["/a one.jpg", "/b's.jpg"]
        def fake(serial, *args, **kwargs):
            return b"123 1700000000\n456 1700000001\n"
        self.assertEqual(remote_stats(fake, "test", paths),
                         {paths[0]: (123, 1700000000), paths[1]: (456, 1700000001)})

    def test_stats_fallback(self):
        def fake(serial, *args, **kwargs):
            if "/a /b" in args[-1]:
                raise RuntimeError("batch failed")
            if "/b" in args[-1]:
                raise RuntimeError("missing")
            return b"10 1700000000\n"
        self.assertEqual(remote_stats(fake, "test", ["/a", "/b"]),
                         {"/a": (10, 1700000000), "/b": None})

    def test_hash_order(self):
        paths = ["/a.jpg", "/b.jpg"]
        first, second = "a"*64, "b"*64
        def fake(serial, *args, **kwargs):
            return (first + "  /a.jpg\n" + second + "  /b.jpg\n").encode()
        self.assertEqual(remote_hashes(fake, "test", paths), dict(zip(paths,[first,second])))

    def test_categories(self):
        self.assertEqual(category("Pictures/Tumblr"), "Tumblr")
        self.assertEqual(category("Android/media/com.whatsapp/WhatsApp/Media"), "WhatsApp")
        self.assertEqual(category("DCIM/Camera"), "Camera")

if __name__ == "__main__":
    unittest.main()
