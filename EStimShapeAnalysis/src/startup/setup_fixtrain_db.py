"""
Set up (or switch to) the FixTrain database for one monkey.

FixTrain (fixation training) keeps ONE database per monkey, allen_fixtrain_<monkey>, used for
every fixation training session, so the eye calibration carries over and improves from session
to session. This is separate from startup_system.py, which makes new per-session databases for
real experiments.

What it does:
  1. If allen_fixtrain_<monkey> doesn't exist: creates it from the template DB (table structure
     of every table + SystemVar values, so screen geometry etc. match the rig) and resets the eye
     calibration to identity (new monkey). If it already exists it is left untouched (never
     recreated).
  2. Points shellScripts/xper.properties.fixtrain (jdbc.url, fixtrain.image_directory) and
     VERSION_FIXTRAIN in shellScripts/version at that database, so cFixTrain uses it.
  3. Makes the shared FixTrain image folder if it's missing.

Run it once per monkey, and again whenever you switch which monkey you are training.
Then run cFixTrain.
"""
import os

import mysql.connector

from src.startup import db_ip
from src.startup.db_factory import database_exists, migrate_database
from src.startup.setup_xper_properties_and_dirs import XperPropertiesModifier, make_path
from src.startup.startup_system import (BASE_PATH, HOST, PASS, SHELL_SCRIPTS_PATH, TEMPLATE_DATE,
                                        TEMPLATE_LOCATION_ID, TEMPLATE_TYPE, USER)


def main():
    # ---------------- PARAMETERS ----------------
    monkey = ""  # e.g. "monkeyname" -> database allen_fixtrain_monkeyname

    # DB whose table structure + SystemVar values the new FixTrain DB starts from
    template_db = f"allen_ga_{TEMPLATE_TYPE}_{TEMPLATE_DATE}_{TEMPLATE_LOCATION_ID}"

    # Folder of images shown as fixation targets (on this computer); the experiment
    # computer reads it through the sftp mount, like the GA pngs.
    image_dir = f"{BASE_PATH}/fixtrain/images"
    r2_sftp = f"/run/user/1004/gvfs/sftp:host={db_ip}"
    # --------------------------------------------

    if not monkey:
        raise ValueError("Set `monkey` at the top of main() in setup_fixtrain_db.py")
    db_name = fixtrain_database_name(monkey)

    if fixtrain_database_exists(db_name):
        print(f"{db_name} already exists: using it as is (not recreated).")
    else:
        print(f"Creating {db_name} from template {template_db} ...")
        create_fixtrain_database(template_db, db_name)
        reset_eye_calibration(db_name)
        print(f"Created {db_name} with a reset (identity) eye calibration.")

    update_properties(db_name, image_dir, r2_sftp)
    update_version_shellscript(db_name)

    make_path(image_dir)
    if not any(f.lower().endswith((".png", ".jpg", ".jpeg", ".bmp")) for f in os.listdir(image_dir)):
        print("\n" + "!" * 80)
        print(f"WARNING: no images in {image_dir}. Put the fixation training images there "
              f"before running cFixTrain (the random-image target needs them).")
        print("!" * 80 + "\n")

    print(f"\nFixTrain is set to {db_name}. Next: run cFixTrain.")


def fixtrain_database_name(monkey: str) -> str:
    return f"allen_fixtrain_{monkey.strip().lower()}"


def fixtrain_database_exists(db_name: str) -> bool:
    conn = mysql.connector.connect(host=HOST, user=USER, password=PASS)
    try:
        return database_exists(conn.cursor(), db_name)
    finally:
        conn.close()


def create_fixtrain_database(template_db: str, db_name: str) -> None:
    source = {'host': HOST, 'user': USER, 'password': PASS, 'database': template_db}
    dest = {'host': HOST, 'user': USER, 'password': PASS, 'database': db_name}
    migrate_database(source, dest, copy_data_tables=["SystemVar"])
    if not fixtrain_database_exists(db_name):
        raise RuntimeError(f"Failed to create {db_name}")


def reset_eye_calibration(db_name: str) -> None:
    """Identity mapping and zero eye zero, same values as the clearEyeCal shellScripts."""
    conn = mysql.connector.connect(host=HOST, user=USER, password=PASS, database=db_name)
    cursor = conn.cursor()
    names = ['xper_left_iscan_eye_zero', 'xper_right_iscan_eye_zero',
             'xper_left_iscan_mapping_algorithm_parameter', 'xper_right_iscan_mapping_algorithm_parameter']
    for name in names:
        cursor.execute("DELETE FROM SystemVar WHERE name = %s", (name,))
    rows = []
    for eye in ("left", "right"):
        for arr_ind, val in enumerate(['1', '0', '0', '1']):  # Sxh, Sxv, Syh, Syv
            rows.append((f'xper_{eye}_iscan_mapping_algorithm_parameter', arr_ind, 1097000000000340, val))
        for arr_ind in (0, 1):
            rows.append((f'xper_{eye}_iscan_eye_zero', arr_ind, 1097000000000320, '0'))
    cursor.executemany("INSERT INTO SystemVar (name, arr_ind, tstamp, val) VALUES (%s, %s, %s, %s)", rows)
    conn.commit()
    conn.close()


def update_properties(db_name: str, image_dir: str, r2_sftp: str) -> None:
    path = f"{SHELL_SCRIPTS_PATH}/xper.properties.fixtrain"
    modifier = XperPropertiesModifier(path)
    modifier.replace_property("jdbc.url", f"jdbc:mysql://{db_ip}/{db_name}?rewriteBatchedStatements=true")
    modifier.replace_property("fixtrain.image_directory", f"{r2_sftp}{image_dir}")
    modifier.save_changes()
    print(f"{path} now points to {db_name}.")


def update_version_shellscript(db_name: str) -> None:
    path = f"{SHELL_SCRIPTS_PATH}/version"
    with open(path, 'r') as f:
        lines = f.readlines()
    lines = [line for line in lines if not line.startswith("VERSION_FIXTRAIN=")]
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lines.append(f"VERSION_FIXTRAIN={db_name}\n")
    with open(path, 'w') as f:
        f.writelines(lines)
    print(f"{path}: VERSION_FIXTRAIN={db_name}")


if __name__ == "__main__":
    main()
