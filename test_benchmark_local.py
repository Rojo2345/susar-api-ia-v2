import csv
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import benchmark_modelos_susar as b


class BenchmarkSinCreditosTests(unittest.TestCase):
    def test_normaliza_pais(self):
        self.assertTrue(b.comparar_campo(
            "pais", "UNITED KINGDOM OF GREAT BRITAIN AND NORTHERN IRELAND",
            "United Kingdom"))
        self.assertTrue(b.comparar_campo(
            "pais", "UNITED STATES OF AMERICA", "USA"))
        self.assertFalse(b.comparar_campo(
            "pais", "UNITED STATES OF AMERICA", "UNITED"))

    def test_precio_con_cache(self):
        # 900 sin caché + 100 cache + 200 salida.
        esperado = (900*0.10 + 100*0.01 + 200*0.50) / 1_000_000
        self.assertAlmostEqual(
            b.costo_usd("gpt-6-luna", 1000, 100, 200), esperado)

    def test_modo_sin_ejecutar_no_exige_api_key(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf = "caso.pdf"
            zippath = root / "casos.zip"
            with zipfile.ZipFile(zippath, "w") as z:
                z.writestr("Reportes/" + pdf, b"PDF simulated")
            sample = root / "muestra.csv"
            with sample.open("w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=("archivo", *b.CAMPOS))
                w.writeheader()
                w.writerow({"archivo": pdf, **{k: "x" for k in b.CAMPOS}})
            proc = subprocess.run(
                [sys.executable, str(ROOT / "benchmark_modelos_susar.py"),
                 "--zip", str(zippath), "--muestra", str(sample), "--limite", "1"],
                capture_output=True, text=True, timeout=20
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("0 llamadas", proc.stdout)


if __name__ == "__main__":
    unittest.main()
