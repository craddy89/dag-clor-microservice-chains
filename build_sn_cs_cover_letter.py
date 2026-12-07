# -*- coding: utf-8 -*-
"""
One-page Cover Letter generator for SN Computer Science submission.
"""

import os
import subprocess
import zipfile
import docx
import pymupdf
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Cm, Pt, RGBColor

from build_sn_cs_manuscript import (
    AFFIL_TEXT,
    AUTHOR_NAME,
    EMAIL_ORCID,
    REPO_DIR,
    TITLE_TEXT,
    sanitize_metadata,
)

OUT_COVER = r"C:\Users\yaksu\Downloads\Cover_Letter_SN_Computer_Science_Ivan_Yaksun.docx"
PREVIEW_PDF = os.path.join(REPO_DIR, "preview_sn_cover.pdf")
PREVIEW_PNG = os.path.join(REPO_DIR, "preview_pages", "sn_cover_p01.png")


def add_p(doc, text, bold=False, italic=False, size_pt=10.5, after_pt=7, align=WD_ALIGN_PARAGRAPH.LEFT, color=None):
    p = doc.add_paragraph()
    p.alignment = align
    p.paragraph_format.line_spacing = 1.15
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after = Pt(after_pt)
    r = p.add_run(text)
    r.font.name = "Times New Roman"
    r.font.size = Pt(size_pt)
    r.bold = bold
    r.italic = italic
    if color is not None:
        r.font.color.rgb = color
    return p


def build_cover_letter():
    doc = docx.Document()
    sec = doc.sections[0]
    sec.page_width = Cm(21.0)
    sec.page_height = Cm(29.7)
    sec.top_margin = Cm(2.0)
    sec.bottom_margin = Cm(2.0)
    sec.left_margin = Cm(2.2)
    sec.right_margin = Cm(2.2)

    st = doc.styles["Normal"]
    st.font.name = "Times New Roman"
    st.font.size = Pt(10.5)
    st.font.color.rgb = RGBColor(0, 0, 0)

    # Sender header
    add_p(doc, AUTHOR_NAME, bold=True, size_pt=12.5, after_pt=2)
    add_p(doc, AFFIL_TEXT, italic=True, size_pt=9.5, after_pt=2)
    add_p(doc, EMAIL_ORCID, size_pt=9.5, after_pt=10, color=RGBColor(40, 60, 100))

    add_p(doc, "December 7, 2026", size_pt=10.5, after_pt=10)

    add_p(doc, "To: The Editorial Board, SN Computer Science", bold=True, size_pt=10.5, after_pt=2)
    add_p(doc, "Springer Nature", size_pt=10.5, after_pt=10)

    add_p(
        doc,
        f"Subject: Original Research Submission - \"{TITLE_TEXT}\"",
        bold=True,
        size_pt=10.5,
        after_pt=9,
    )

    add_p(doc, "Dear Editors,", size_pt=10.5, after_pt=7)

    add_p(
        doc,
        f"Please accept the enclosed original research manuscript, \"{TITLE_TEXT},\" "
        "for consideration in SN Computer Science under the Cloud and Distributed Computing track. "
        "This study investigates resource orchestration for multi-tier containerized microservice pipelines "
        "operating under Linux Completely Fair Scheduler (CFS) bandwidth control and non-stationary "
        "Markov-Modulated Poisson Process (MMPP) burst arrivals.",
        align=WD_ALIGN_PARAGRAPH.JUSTIFY,
        after_pt=7,
    )

    add_p(
        doc,
        "Existing Kubernetes autoscalers and sliding-window recommenders size containers per stage in isolation "
        "using mean CPU utilization or trailing resource histograms, overlooking two cascading multi-tier failure modes: "
        "(1) super-Poissonian burst dispersion propagation from upstream stages into downstream queues and pre-GC heap "
        "allocations, and (2) an asymmetric thread-pool interaction where oversized handler pools incur heavy Linux "
        "CFS CPU throttling while naive quota-capped handler pools deadlock synchronous downstream RPCs.",
        align=WD_ALIGN_PARAGRAPH.JUSTIFY,
        after_pt=7,
    )

    add_p(
        doc,
        "To resolve both limitations, we introduce DAG-CLOR, a closed-loop multi-tier orchestration framework unifying "
        "Whitt's Queueing Network Analyzer (QNA) dispersion propagation, two-moment end-to-end Gamma convolution, "
        "KKT-guided latency-budget decomposition with decoupled non-blocking I/O and CPU-aligned compute pools, and a "
        "hysteretic cgroups feedback loop. Across 248 event-driven multi-tier simulations (including 10-seed statistical "
        "comparisons against Static, Kubernetes HPA+VPA, Autopilot-style sliding windows, and Erms-style piecewise "
        "splitters with Wilcoxon tests and ablations), DAG-CLOR predicts end-to-end P99 latency within 2.32% mean "
        "absolute error, guarantees 100.0% zero-OOM SLO compliance across stationary and MMPP flash workloads, and "
        "reduces monthly infrastructure expenditure by 18.6% to 51.2% under high and flash load. Live three-container "
        "Docker Engine experiments confirm zero dropped requests across 2,122 MMPP burst invocations, a 96.1% to 99.4% "
        "reduction in Linux kernel CFS throttling stalls, and 5.8x to 7.5x lower real end-to-end P99 latency.",
        align=WD_ALIGN_PARAGRAPH.JUSTIFY,
        after_pt=7,
    )

    add_p(
        doc,
        "I confirm that this manuscript represents completely original research, has not been published previously, "
        "and is not under consideration for publication elsewhere. I have no conflicts of interest to disclose, and all "
        "source code, unit tests, discrete-event simulators, Docker benchmark manifests, and experimental datasets are "
        "publicly available for peer review and reproducibility at "
        "https://github.com/craddy89/dag-clor-microservice-chains.",
        align=WD_ALIGN_PARAGRAPH.JUSTIFY,
        after_pt=9,
    )

    add_p(doc, "Thank you for your time and consideration.", after_pt=10)
    add_p(doc, "Sincerely,", after_pt=10)
    add_p(doc, AUTHOR_NAME, bold=True, after_pt=2)
    add_p(doc, "PhD Candidate, Department of Computer Information Systems and Technologies, IAPM, Kyiv, Ukraine", size_pt=9.5, after_pt=2)
    add_p(doc, "ivan.yaksun@iapm.edu.ua | ORCID: 0009-0008-3487-3367", size_pt=9.5, after_pt=0)

    os.makedirs(os.path.dirname(OUT_COVER), exist_ok=True)
    doc.save(OUT_COVER)
    sanitize_metadata(OUT_COVER)
    with zipfile.ZipFile(OUT_COVER, "r") as zf_check:
        for zname in zf_check.namelist():
            if zname.endswith(".xml") or zname.endswith(".rels"):
                ztxt = zf_check.read(zname).decode("utf-8", errors="ignore")
                assert "\u2014" not in ztxt, f"Em dash found in {zname}"
                assert "\u2013" not in ztxt, f"En dash found in {zname}"

    abs_doc = os.path.abspath(OUT_COVER).replace("'", "''")
    abs_pdf = os.path.abspath(PREVIEW_PDF).replace("'", "''")
    ps = f"""
$ErrorActionPreference = "Stop"
$word = New-Object -ComObject Word.Application
$word.Visible = $false
$word.DisplayAlerts = 0
try {{
    $doc = $word.Documents.Open('{abs_doc}')
    $doc.ExportAsFixedFormat('{abs_pdf}', 17)
    $doc.Close($false)
}} finally {{
    $word.Quit()
}}
"""
    res = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(res.stderr)
    pdf = pymupdf.open(PREVIEW_PDF)
    print(f"Rendered Cover Letter: {len(pdf)} page(s) -> {OUT_COVER}")
    pdf[0].get_pixmap(dpi=130).save(PREVIEW_PNG)
    pdf.close()


if __name__ == "__main__":
    build_cover_letter()
