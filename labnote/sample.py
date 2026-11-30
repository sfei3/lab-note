"""A small, self-contained example for the first-run experiment board."""
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image, ImageDraw

from .core import Vault


def populate(vault: Vault) -> str:
    name = "Sample qPCR"
    with TemporaryDirectory() as tmp:
        source = Path(tmp)
        plate = source / "illustrative_ct.csv"
        plate.write_text("sample,target_ct,reference_ct\nA,23,20\nB,24,20\n", encoding="utf-8")
        raw, _ = vault.import_raw(plate, title="Illustrative plate readings", experiment=name, assay="qPCR")
        table = source / "relative_expression.csv"
        table.write_text("sample,delta_ct,relative_expression\nA,3,1.0\nB,4,0.5\n", encoding="utf-8")
        result = vault.derive("processed", "Expression relative to sample A", [raw.id], status="final",
                              method="Calculate 2^(-ΔΔCt)", params={"reference_sample": "A"}, files=[table])
        image = Image.new("RGB", (400, 210), "#faf9ff")
        draw = ImageDraw.Draw(image)
        draw.text((18, 12), "Relative expression", fill="#221c48")
        for left, height, label in [(80, 110, "A   1.0"), (225, 55, "B   0.5")]:
            draw.rectangle((left, 165-height, left+75, 165), fill="#5b45d6")
            draw.text((left+10, 173), label, fill="#221c48")
        path = source / "relative-expression.png"
        image.save(path)
        figure = vault.derive("figure", "Relative expression by sample", [result.id],
                              files=[path], method="Plot normalized expression", status="final")
        vault.derive("conclusion", "Sample B has half the relative expression of A", [figure.id],
                     text="This example uses synthetic readings for the experiment walkthrough.", status="final")
    return name
