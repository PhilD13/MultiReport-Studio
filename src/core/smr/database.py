from typing import List
from src.core.smr.models import SMRRule

SMR_DATABASE: List[SMRRule] = [
    # -------------------------------------------------------------
    # WESTERN DIGITAL (WD01 - WD22)
    # -------------------------------------------------------------
    SMRRule("WD01", "Western Digital", "WDC WD", ["40", "60"], "EDAZ", "WD Elements (3.5)", "4TB, 6TB"),
    SMRRule("WD02", "Western Digital", "WDC WD", ["20", "30", "40", "60"], "EFAX", "WD Red (3.5)", "2TB, 3TB, 4TB, 6TB"),
    SMRRule("WD03", "Western Digital", "WDC WD", ["40", "60"], "EMAZ", "WD Elements / MyBook / Easystore (3.5)", "6TB"),
    SMRRule("WD04", "Western Digital", "WDC WD", ["20", "30", "40", "60"], "EZAZ", "WD Blue / Elements (3.5)", "2TB, 3TB, 4TB, 6TB"),
    SMRRule("WD05", "Western Digital", "WDC WD", ["5000"], "LPSX", "WD Black (2.5)", "500GB"),
    SMRRule("WD06", "Western Digital", "WDC WD", ["9000"], "LPZX", "WD Blue (2.5)", "900GB"),
    SMRRule("WD07", "Western Digital", "WDC WD", ["40", "50"], "NDZM", "WD ArmorATD / MyPassport / G-DRIVE (2.5)", "4TB, 5TB"),
    SMRRule("WD08", "Western Digital", "WDC WD", ["40", "50"], "NDZW", "WD MyPassport (2.5)", "4TB, 5TB"),
    SMRRule("WD09", "Western Digital", "WDC WD", ["30"], "NMRW", "WD Easystore (2.5)", "3TB"),
    SMRRule("WD10", "Western Digital", "WDC WD", ["40"], "NMZM", "WD ArmorATD / MyPassport / G-DRIVE (2.5)", "4TB"),
    SMRRule("WD11", "Western Digital", "WDC WD", ["30", "40", "50"], "NMZW", "WD P10 / Elements / Easystore / Xbox (2.5)", "4TB"),
    SMRRule("WD12", "Western Digital", "WDC WD", ["40"], "NPZZ", "WD Blue (2.5)", "4TB"),
    SMRRule("WD13", "Western Digital", "WDC WD", ["10", "20"], "SDZM", "WD MyPassport (2.5)", "1TB, 2TB"),
    SMRRule("WD14", "Western Digital", "WDC WD", ["10", "20"], "SMZM", "WD ArmorATD / G-DRIVE (2.5)", "1TB, 2TB"),
    SMRRule("WD15", "Western Digital", "WDC WD", ["10", "20"], "SDZW", "WD MyPassport (2.5)", "1TB, 2TB"),
    SMRRule("WD16", "Western Digital", "WDC WD", ["10", "20"], "SMZW", "WD P10 / Easystore / Elements (2.5)", "2TB"),
    SMRRule("WD17", "Western Digital", "WDC WD", ["10"], "SPSX", "WD Black (2.5)", "1TB"),
    SMRRule("WD18", "Western Digital", "WDC WD", ["10"], "SPWX", "WD Blue (2.5)", "1TB"),
    SMRRule("WD19", "Western Digital", "WDC WD", ["10", "20"], "SPZX", "WD Blue (2.5)", "1TB, 2TB"),
    SMRRule("WD20", "Western Digital", "WSH", ["723200", "723220"], "AL", "WD Ultrastar DC HC690 (3.5)", "30TB, 32TB"),
    SMRRule("WD21", "Western Digital", "ULTRASTAR", ["HC650", "HC670"], "TB", "WD Ultrastar DC HC650/HC670 (3.5)", "20TB, 26TB"),
    SMRRule("WD22", "Western Digital", "ULTRASTAR", ["HC680", "26TB", "27TB", "28TB"], "", "WD Ultrastar DC HC680 (3.5)", "26TB, 27TB, 28TB"),

    # -------------------------------------------------------------
    # HGST (Hitachi / Western Digital) (HGST01 - HGST14)
    # -------------------------------------------------------------
    SMRRule("HGST01", "HGST", "HSH72", ["1414", "1415"], "AL42M0", "Ultrastar HC620 (3.5)", "14TB, 15TB"),
    SMRRule("HGST02", "HGST", "HSH72", ["1414", "1415"], "AL42M4", "Ultrastar HC620 (3.5)", "14TB, 15TB"),
    SMRRule("HGST03", "HGST", "HSH72", ["1414", "1415"], "AL52M0", "Ultrastar HC620 (3.5)", "14TB, 15TB"),
    SMRRule("HGST04", "HGST", "HSH72", ["1414", "1415"], "AL52M4", "Ultrastar HC620 (3.5)", "14TB, 15TB"),
    SMRRule("HGST05", "HGST", "HSH72", ["1414", "1415"], "ALE6M0", "Ultrastar HC620 (3.5)", "14TB, 15TB"),
    SMRRule("HGST06", "HGST", "HSH72", ["1414", "1415"], "ALE6M4", "Ultrastar HC620 (3.5)", "14TB, 15TB"),
    SMRRule("HGST07", "HGST", "HSH72", ["1414", "1415"], "ALN6M0", "Ultrastar HC620 (3.5)", "14TB, 15TB"),
    SMRRule("HGST08", "HGST", "HSH72", ["1414", "1415"], "ALN6M4", "Ultrastar HC620 (3.5)", "14TB, 15TB"),
    SMRRule("HGST09", "HGST", "WSH72", ["2020"], "ALN6L1", "Ultrastar HC650 (3.5)", "20TB"),
    SMRRule("HGST10", "HGST", "WSH72", ["2020"], "ALN6L4", "Ultrastar HC650 (3.5)", "20TB"),
    SMRRule("HGST11", "HGST", "WSH72", ["2020"], "ALN6L5", "Ultrastar HC650 (3.5)", "20TB"),
    SMRRule("HGST12", "HGST", "WSH72", ["2020"], "AL4201", "Ultrastar HC650 (3.5)", "20TB"),
    SMRRule("HGST13", "HGST", "WSH72", ["2020"], "AL4204", "Ultrastar HC650 (3.5)", "20TB"),
    SMRRule("HGST14", "HGST", "WSH72", ["2020"], "AL4205", "Ultrastar HC650 (3.5)", "20TB"),

    # -------------------------------------------------------------
    # SEAGATE (ST01 - ST36)
    # -------------------------------------------------------------
    SMRRule("ST01", "Seagate", "ST", ["6000", "8000"], "AS0002", "Archive (3.5)", "6TB, 8TB"),
    SMRRule("ST02", "Seagate", "ST", ["8000"], "AS0003", "Exos (3.5)", "8TB"),
    SMRRule("ST03", "Seagate", "ST", ["5000"], "AS0011", "Archive (3.5)", "5TB"),
    SMRRule("ST04", "Seagate", "ST", ["4000", "5000"], "DM000", "Desktop / Expansion (3.5)", "4TB, 5TB"),
    SMRRule("ST05", "Seagate", "ST", ["5000", "6000"], "DM003", "Barracuda / Expansion (3.5)", "5TB, 6TB"),
    SMRRule("ST06", "Seagate", "ST", ["4000", "8000"], "DM004", "Barracuda / LaCie (3.5)", "4TB, 8TB"),
    SMRRule("ST07", "Seagate", "ST", ["2000"], "DM005", "Barracuda (3.5)", "2TB"),
    SMRRule("ST08", "Seagate", "ST", ["3000"], "DM007", "Barracuda (3.5)", "3TB"),
    SMRRule("ST09", "Seagate", "ST", ["2000"], "DM008", "Barracuda (3.5)", "2TB"),
    SMRRule("ST10", "Seagate", "ST", ["500"], "DM009", "Barracuda (3.5)", "500GB"),
    SMRRule("ST11", "Seagate", "ST", ["5000"], "LM000", "Barracuda / Portable (2.5)", "5TB"),
    SMRRule("ST12", "Seagate", "ST", ["2000"], "LM007", "BackupPlus / Portable (2.5)", "2TB"),
    SMRRule("ST13", "Seagate", "ST", ["2000"], "LM010", "LaCie / BackupPlus (2.5)", "2TB"),
    SMRRule("ST14", "Seagate", "ST", ["2000"], "LM015", "Barracuda / Xbox (2.5)", "2TB"),
    SMRRule("ST15", "Seagate", "ST", ["3000", "4000"], "LM024", "Barracuda / Portable (2.5)", "3TB, 4TB"),
    SMRRule("ST16", "Seagate", "ST", ["500"], "LM030", "Barracuda (2.5)", "500GB"),
    SMRRule("ST17", "Seagate", "ST", ["500"], "LM034", "Barracuda (2.5)", "500GB"),
    SMRRule("ST18", "Seagate", "ST", ["1000"], "LM035", "BackupPlus / Portable (2.5)", "1TB"),
    SMRRule("ST19", "Seagate", "ST", ["1000"], "LM038", "LaCie / BackupPlus (2.5)", "1TB"),
    SMRRule("ST20", "Seagate", "ST", ["1000"], "LM048", "Barracuda (2.5)", "1TB"),
    SMRRule("ST21", "Seagate", "ST", ["1000"], "LM049", "Barracuda (2.5)", "1TB"),
    SMRRule("ST22", "Seagate", "ST", ["2000"], "LX001", "FireCuda SSHD (2.5)", "2TB"),
    SMRRule("ST23", "Seagate", "ST", ["1000"], "LX015", "FireCuda SSHD (2.5)", "1TB"),
    SMRRule("ST24", "Seagate", "ST", ["500"], "LX025", "FireCuda SSHD (2.5)", "500GB"),
    SMRRule("ST25", "Seagate", "ST", ["8000"], "VX002", "Skyhawk Surveillance (3.5)", "8TB"),
    SMRRule("ST26", "Seagate", "ST", ["4000"], "VX005", "Skyhawk Surveillance (3.5)", "4TB"),
    SMRRule("ST27", "Seagate", "ST", ["2000"], "VX007", "Skyhawk Surveillance (3.5)", "2TB"),
    SMRRule("ST28", "Seagate", "ST", ["1000", "8000"], "VX008", "Skyhawk Surveillance (3.5)", "1TB, 8TB"),
    SMRRule("ST29", "Seagate", "ST", ["6000"], "VX010", "Skyhawk Surveillance (3.5)", "6TB"),
    SMRRule("ST30", "Seagate", "ST", ["6000"], "VX011", "Skyhawk Surveillance (3.5)", "6TB"),
    SMRRule("ST31", "Seagate", "ST", ["2000"], "VX012", "Skyhawk Surveillance (3.5)", "2TB"),
    SMRRule("ST32", "Seagate", "ST", ["4000"], "VX013", "Skyhawk Surveillance (3.5)", "4TB"),
    SMRRule("ST33", "Seagate", "ST", ["2000"], "VX015", "Skyhawk Surveillance (3.5)", "2TB"),
    SMRRule("ST34", "Seagate", "ST", ["3000"], "VX016", "Skyhawk Surveillance (3.5)", "3TB"),
    SMRRule("ST35", "Seagate", "ST", ["3000"], "VX017", "Skyhawk Surveillance (3.5)", "3TB"),
    SMRRule("ST36", "Seagate", "ST", ["32000", "36000"], "NM003K", "Mosaic 3+ (3.5)", "32TB, 36TB"),

    # -------------------------------------------------------------
    # TOSHIBA (TO01 - TO10)
    # -------------------------------------------------------------
    SMRRule("TO01", "Toshiba", "DT02", ["400", "600"], "ABA", "DT02 Desktop (3.5)", "4TB, 6TB"),
    SMRRule("TO02", "Toshiba", "MQ04", ["200"], "ABD", "MQ04 Laptop (2.5)", "2TB"),
    SMRRule("TO03", "Toshiba", "MQ04", ["100"], "ABF", "MQ04 Laptop (2.5)", "1TB"),
    SMRRule("TO04", "Toshiba", "MQ04", ["400"], "UBB", "Canvio External (2.5)", "4TB"),
    SMRRule("TO05", "Toshiba", "MQ04", ["200"], "UBD", "Canvio External (2.5)", "2TB"),
    SMRRule("TO06", "Toshiba", "MQ04", ["100"], "UBF", "Canvio External (2.5)", "1TB"),
    SMRRule("TO07", "Toshiba", "HDWC", ["360"], "EK3JB", "Canvio Desk (3.5)", "6TB"),
    SMRRule("TO08", "Toshiba", "HDWD", ["240", "260", "320"], "UZSVA", "P300 Desktop (3.5)", "2TB, 4TB, 6TB"),
    SMRRule("TO09", "Toshiba", "HDWL", ["110", "120"], "EZSTA", "L200 Laptop (2.5)", "1TB, 2TB"),
    SMRRule("TO10", "Toshiba", "HDWL", ["110", "120"], "UZSVA", "L200 Laptop (2.5)", "1TB, 2TB"),
]
