"""The app's pages, in sidebar order: (file under pages/, title, icon)."""

PAGES: tuple[tuple[str, str, str], ...] = (
    ("pages/migrations.py", "Migrations", ":material/folder_open:"),
    ("pages/source_profile.py", "Source & Profile", ":material/query_stats:"),
    ("pages/objective.py", "Objective", ":material/flag:"),
    ("pages/design.py", "Design", ":material/schema:"),
    ("pages/mappings_review.py", "Mappings & Review", ":material/rule:"),
    ("pages/generated_code.py", "Code", ":material/code:"),
    ("pages/runs_report.py", "Runs & Report", ":material/play_circle:"),
    ("pages/drift.py", "Drift", ":material/difference:"),
    ("pages/evaluation.py", "Evaluation", ":material/fact_check:"),
)
