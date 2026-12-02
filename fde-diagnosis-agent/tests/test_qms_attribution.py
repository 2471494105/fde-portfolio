"""建单失败的归因测试：只有"环境"才豁免，模型自己的错必须留在分母里。

D-10 的原始形态是「只要建单全失败就记 env」——于是传错设备号、参数枚举写错、
我方 500 都被算成"环境干扰"，从能力分母里剔掉。报告上读起来像"QMS 没起"，
实际是模型没核对铭牌。这一组测试钉住四档的分界。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval.run_eval import _qms_err_kind, _qms_waivable  # noqa: E402


class QmsErrKindTest(unittest.TestCase):
    def test_device_not_found_is_model(self):
        """传错设备号：工具明确给了 state，就不该靠猜错误文本。"""
        self.assertEqual(
            _qms_err_kind({"error": "设备 CX-999 不在设备台账里，不能建单",
                           "state": "device_not_found"}),
            "model")

    def test_param_validation_is_model(self):
        """参数枚举写错：problem_codes 非空就是模型的输入问题。"""
        self.assertEqual(
            _qms_err_kind({"error": "建单参数校验未通过，工单未创建",
                           "problems": ["severity 不在允许集"],
                           "problem_codes": ["bad_enum"]}),
            "model")

    def test_system_unavailable_is_env(self):
        """台账库连不上：这是环境，不是模型。"""
        self.assertEqual(
            _qms_err_kind({"error": "连接被拒绝", "state": "system_unavailable"}),
            "env")

    def test_http_500_is_server_not_env(self):
        """我方 mock 的 500（含 D-4 唯一索引竞态）是缺陷，不是环境。"""
        self.assertEqual(
            _qms_err_kind({"error": "QMS HTTP 异常：500", "http_status": 500}),
            "server")

    def test_http_200_but_unusable_is_server(self):
        """服务方说成功、返回的却不是 JSON：协议缺陷，同属 server。"""
        self.assertEqual(
            _qms_err_kind({"error": "QMS 返回非 JSON，无法判断建单是否成功",
                           "http_status": 200}),
            "server")

    def test_connection_refused_without_state_falls_back_to_text(self):
        """没有 state 也没 http_status 时，只能靠特征串——这条是 10061 的真实形状。"""
        self.assertEqual(
            _qms_err_kind({"error": "mock QMS 不可达（http://127.0.0.1:9101）："
                                    "[WinError 10061] 由于目标计算机积极拒绝，无法连接"}),
            "env")

    def test_biz_reject_is_business(self):
        """业务码非 0：服务方按规则拒单，不归模型也不归环境。"""
        self.assertEqual(
            _qms_err_kind({"error": "QMS 业务失败，工单未创建",
                           "http_status": 200, "biz_code": 10403}),
            "business")

    def test_nothing_recognizable_is_unknown(self):
        """判不出来时显式记 unknown，不默认归 env——默认归 env 就是 D-10 本身。"""
        self.assertEqual(_qms_err_kind({"error": "无法解析的返回"}), "unknown")


class QmsWaivableTest(unittest.TestCase):
    def test_all_env_waives(self):
        errs = [("env", "mock QMS 不可达"), ("env", "连接被拒绝")]
        self.assertEqual(_qms_waivable(errs, 0), "连接被拒绝")

    def test_one_model_error_blocks_waive(self):
        """只要有一条是模型侧，整条用例就不能当环境干扰放过。"""
        errs = [("env", "mock QMS 不可达"), ("model", "设备 CX-999 不在设备台账里")]
        self.assertEqual(_qms_waivable(errs, 0), "")

    def test_one_server_error_blocks_waive(self):
        """500 被吞进 env 就是 D-4 与 D-10 叠在一起，报告会说"环境干扰"。"""
        errs = [("env", "mock QMS 不可达"), ("server", "QMS HTTP 异常：500")]
        self.assertEqual(_qms_waivable(errs, 0), "")

    def test_success_anywhere_blocks_waive(self):
        """有一次建成了，说明通道是通的，失败就不能记成环境。"""
        errs = [("env", "mock QMS 不可达")]
        self.assertEqual(_qms_waivable(errs, 1), "")

    def test_no_error_is_not_waivable(self):
        self.assertEqual(_qms_waivable([], 0), "")


if __name__ == "__main__":
    unittest.main()
