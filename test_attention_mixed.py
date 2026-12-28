import unittest

from qa_attention_mixed import sampled_load, evaluate


class MixedTest(unittest.TestCase):
    def test_rotation_is_mandatory(self):
        with self.assertRaises(ValueError):
            evaluate([])

    def test_load_has_two_distinct_devices_and_no_interpolation_over_gaps(self):
        rows = [
            dict(
                s=i / 2,
                cards=[
                    ["0", "device", "12000", "0", x],
                    ["1", "device", "12000", "0", y],
                ],
            )
            for i, (x, y) in enumerate([("0", "0"), ("50", "100"), ("0", "100")])
        ]
        v = sampled_load(rows, 0.25, 1)
        self.assertEqual(v["covered_s"], 0.75)
        self.assertEqual(v["device_s"], [0.125, 0.75])
        for key, bad in [
            ("s", -0.2),
            ("s", 5),
            ("cards", [["1", "100"]]),
            ("cards", [["0", "99"], ["1", "101"]]),
            (
                "cards",
                [["0", "device", "42", "0", "99"], ["1", "device", "44", "0", "101"]],
            ),
        ]:
            with self.subTest(key=key, bad=bad):
                with self.assertRaises(ValueError):
                    sampled_load(
                        [rows[0], dict(rows[1], **{key: bad}), rows[-1]], 0.25, 1
                    )
        with self.assertRaises(ValueError):
            sampled_load(rows, 0.25, 1.5)
