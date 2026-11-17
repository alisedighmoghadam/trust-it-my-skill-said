import logging
import sys
from pathlib import Path

SRC_PATH = Path(__file__).resolve().parent / "src"
sys.path.insert(0, str(SRC_PATH))

from skills_db import SkillsDB  # noqa: E402
from utils import detect_languages, english_skills, language_stats, save_english_skills  # noqa: E402


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")

    with SkillsDB() as db:  # read-only: nothing here modifies the release database
        db.export_parquet()  # data/parquet/<table>.parquet; existing files are skipped
        for table in db.tables():
            db.preview(table, n=10)

        detect_languages(db)  # data/parquet/skill_languages.parquet; skipped if it exists
        save_english_skills(db)  # data/instances/01_english_skills.parquet: input of the next filter
        print("\n=== skill languages ===")
        language_stats(db).show(max_rows=30)

        english = english_skills(db)
        print(f"\n=== English skills: {english.count('*').fetchone()[0]:,} ===")
        english.select("repo_full_name, path, name, english_share, body_chars").limit(10).show(max_col_width=40)


if __name__ == "__main__":  # required: language detection spawns worker processes
    main()
