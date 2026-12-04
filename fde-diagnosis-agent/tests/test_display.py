"""消费面口径投影的测试。

这条判据要挡的东西只有一个：**用投影的口气做推断**。
投影（产线A-01 → 1号工位）是一对一声明的；推断（2号工位 → 猜它是产线A-01）
没有依据，也不会报错。所以测试的重点不在"能不能转"，在"转不了的时候会不会停"。
"""

import unittest

from app.ds.display import DisplayProjection, DisplayProjectionError

SPEC = {
    "columns": {
        "line": {"产线A": "A线"},
        "station": {"产线A-01": "1号工位", "产线A-02": "2号工位"},
    }
}


class DisplayProjectionTest(unittest.TestCase):
    def setUp(self):
        self.proj = DisplayProjection(SPEC)

    def test_project_rewrites_registered_values(self):
        out = self.proj.project([{"device_id": "CX-101", "line": "产线A",
                                  "station": "产线A-01"}])
        self.assertEqual(out[0]["line"], "A线")
        self.assertEqual(out[0]["station"], "1号工位")
        self.assertEqual(out[0]["device_id"], "CX-101")

    def test_unregistered_value_raises(self):
        """没登记的值必须抛，不能回落原值。

        回落等于让「我们没想过这个叫法」静默通过——下游拿到一个
        谁也不认识的工位名，而没有任何一条判据会说它不认识。
        """
        with self.assertRaises(DisplayProjectionError):
            self.proj.project([{"device_id": "CX-999", "line": "产线Z"}])

    def test_null_is_passed_through(self):
        """空值不参与投影：它不是"没登记的叫法"，是"没给"。"""
        out = self.proj.project([{"device_id": "CX-101", "line": None}])
        self.assertIsNone(out[0]["line"])

    def test_unproject_is_the_inverse(self):
        src = [{"device_id": "CX-101", "line": "产线A", "station": "产线A-02"}]
        back = self.proj.unproject(self.proj.project(src))
        self.assertEqual(back, src)

    def test_unproject_rejects_unknown_display_name(self):
        """逆投影也得抛：它是「消费面是否真由中间层派生」那条断言的一半。"""
        with self.assertRaises(DisplayProjectionError):
            self.proj.unproject([{"device_id": "CX-101", "station": "7号工位"}])

    def test_untouched_columns_are_preserved(self):
        out = self.proj.project([{"device_id": "CX-101", "camera_model": "任意型号"}])
        self.assertEqual(out[0]["camera_model"], "任意型号")

    def test_empty_spec_is_identity_not_error(self):
        """空投影表 = 这一版不需要投影，不是"配置丢了"。

        与 `CheckNotConfigured` 的区别：那边缺词表会让判据静默通过，
        这边不缺就是恒等，缺的是"这条链路本来就该是恒等"的判断。
        """
        out = DisplayProjection({}).project([{"line": "产线A"}])
        self.assertEqual(out[0]["line"], "产线A")


if __name__ == "__main__":
    unittest.main()
