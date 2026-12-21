import unittest
from chronicle.prescription import compile_run, MILE, PrescriptionError


def step(duration, kind="run", **kw):
    return dict(type=kind, duration=duration, **kw)


def build(rows, **kw):
    dto, vol = compile_run(dict(label="Fixture", steps=rows, **kw))
    return dto["workoutSegments"][0]["workoutSteps"], vol


class Running(unittest.TestCase):
    def test_track(self):
        rows = [
            step("1mi", "warmup"),
            step("lap", instructions="Drills"),
            dict(repeat=4, steps=[step("100m")]),
            dict(
                repeat=8,
                between_only=True,
                steps=[step("800m", target="pace:$MP"), step("400m", "recovery")],
            ),
            step("1mi", "cooldown"),
        ]
        steps, v = build(rows, refs={"pace:MP": 420})
        self.assertIsNone(v["total_m"])
        self.assertAlmostEqual(v["fixed_m"], 2 * MILE + 9600)
        self.assertEqual(v["by_type"]["recovery"]["m"], 2800)
        group = steps[3]
        self.assertTrue(group["skipLastRestStep"])
        self.assertEqual(group["numberOfIterations"], 8)
        self.assertEqual(
            group["workoutSteps"][0]["targetType"]["workoutTargetTypeId"], 6
        )
        self.assertEqual(group["workoutSteps"][0]["targetValueOne"], MILE / 420)

    def test_balance(self):
        for n, d, target, work in [
            (2, "1.5mi", "HM", 3 * MILE),
            (8, "1000m", "MP", 8000),
        ]:
            rows = [
                step("2mi", "warmup"),
                dict(
                    repeat=n,
                    between_only=True,
                    steps=[
                        step(d, target="pace:$" + target),
                        step("0.5mi", "recovery"),
                    ],
                ),
                step("remaining", "cooldown"),
            ]
            refs = {"pace:" + target: 410}
            steps, v = build(rows, miles=12, refs=refs)
            self.assertAlmostEqual(
                steps[-1]["endConditionValue"], 10 * MILE - work - (n - 1) * MILE / 2
            )
            with self.assertRaises(PrescriptionError):
                build(rows, miles=3, refs=refs)
            with self.assertRaises(PrescriptionError):
                build([step("lap")] + rows, miles=12, refs=refs)

    def test_progression(self):
        rows = [
            step("1mi", target=f"pace:$MP{10 - i * 3:+}..$MP{15 - i * 3:+}")
            for i in range(6)
        ]
        with self.assertRaises(PrescriptionError):
            build(rows)
        for pace in [400, 420]:
            steps, v = build(rows, miles=6, refs={"pace:MP": pace})
            for i, s in enumerate(steps):
                self.assertAlmostEqual(s["targetValueOne"], MILE / (pace + 15 - i * 3))
                self.assertAlmostEqual(s["targetValueTwo"], MILE / (pace + 10 - i * 3))

    def test_manual_and_discretion(self):
        steps, v = build(
            [
                step("2mi", "warmup"),
                step("lap", "rest", instructions="Press lap at gun"),
                step("5km"),
                step("1mi", "cooldown"),
            ]
        )
        self.assertEqual(
            [s["endConditionValue"] for s in steps], [2 * MILE, None, 5000, MILE]
        )
        _, v = build(
            [step("8mi", instructions="Optional 2-4 strides within run")], miles=8
        )
        self.assertEqual(v["total_m"], 8 * MILE)
        _, v = build(
            [step("14mi"), step("lap", instructions="Finish by 15 miles")], miles=15
        )
        self.assertIsNone(v["total_m"])

    def test_intensity(self):
        steps, _ = build(
            [
                step("140bpm", target="watts:$CP*90%"),
                step("250watts", target="rpm:170-180"),
                step("5min", target="bpm:z3"),
            ],
            refs={"watts:CP": 300},
        )
        self.assertEqual(
            [s["endCondition"]["conditionTypeId"] for s in steps], [6, 5, 2]
        )
        self.assertEqual(steps[0]["targetValueOne"], 270)
        self.assertEqual(steps[2]["zoneNumber"], 3)
        for row in [
            step("0mi"),
            step("1mi", target="bpm:z6"),
            step("lap", target="pace:400-300"),
            dict(repeat=3, between_only=True, steps=[step("1mi")]),
        ]:
            with self.assertRaises(PrescriptionError):
                build([row])
