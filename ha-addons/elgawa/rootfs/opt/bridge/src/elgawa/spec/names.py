"""Seed tables of human-readable names (fallback when MRA data is absent).

Primary source is now the official Machine Readable Appendix (MRA) JSON
(see spec/mra.py + tools/fetch_mra.py). This table is a curated,
committed fallback extracted from MRA v1.4.0 / data v1.3.2 (2026-06-12,
(c) Kanagawa Institute of Technology, ECHONET Consortium).

History: the original hand-made seed (0x01=lighting etc.) was wrong and
was discarded after cross-checking scotty CC const.py, then confirmed
against MRA.
"""
from __future__ import annotations

CLASS_GROUPS: dict[int, str] = {
    0x00: "汎用・センサ関連(?)",
    0x01: "空調機器関連（家庭用）",
    0x02: "住宅・設備関連（給湯・計測・照明・PCS など）",
    0x03: "調理・家事関連",
    0x05: "管理・制御系機器",           # controller EOJ 0x05FF01
    0x06: "情報・機器関連(?)",          # 0x0602 television etc.
    0x0E: "プロファイル（ノード）",      # node profile EOJ 0x0EF000
    0x0F: "HEMS 関連(?)",               # HEMS gateway EOJ 0x0F0201 (not in MRA)
}

# (EGC, EC) -> official MRA class name (ja)
CLASS_CODES: dict[tuple[int, int], str] = {
    (0x00, 0x02): "防犯センサ",
    (0x00, 0x03): "非常ボタン",
    (0x00, 0x07): "人体検知センサ",
    (0x00, 0x11): "温度センサ",
    (0x00, 0x12): "湿度センサ",
    (0x00, 0x16): "風呂沸き上がりセンサ",
    (0x00, 0x1B): "CO2センサ",
    (0x00, 0x1D): "VOCセンサ",
    (0x00, 0x22): "電力量センサ",
    (0x00, 0x23): "電流センサ",
    (0x00, 0xD0): "照度センサ",
    (0x01, 0x30): "家庭用エアコン",
    (0x01, 0x33): "換気扇",
    (0x01, 0x34): "空調換気扇",
    (0x01, 0x35): "空気清浄器",
    (0x01, 0x56): "業務用パッケージエアコン室内機",
    (0x01, 0x57): "業務用パッケージエアコン室外機",
    (0x02, 0x60): "電動ブラインド・日よけ",
    (0x02, 0x63): "電動雨戸・シャッター",
    (0x02, 0x6B): "電気温水器",
    (0x02, 0x6F): "電気錠",
    (0x02, 0x72): "瞬間式給湯器",
    (0x02, 0x73): "浴室暖房乾燥機",
    (0x02, 0x79): "住宅用太陽光発電",
    (0x02, 0x7A): "冷温水熱源機",
    (0x02, 0x7B): "床暖房",
    (0x02, 0x7C): "燃料電池",
    (0x02, 0x7D): "蓄電池",
    (0x02, 0x7E): "電気自動車充放電器",
    (0x02, 0x80): "電力量メータ",
    (0x02, 0x81): "水流量メータ",
    (0x02, 0x82): "ガスメータ",
    (0x02, 0x87): "分電盤メータリング",
    (0x02, 0x88): "低圧スマート電力量メータ",
    (0x02, 0x8A): "高圧スマート電力量メータ",
    (0x02, 0x8D): "スマート電力量サブメータ",
    (0x02, 0x8E): "分散型電源電力量メータ",
    (0x02, 0x8F): "双方向対応高圧スマート電力量メータ",
    (0x02, 0x90): "一般照明",
    (0x02, 0x91): "単機能照明",
    (0x02, 0xA1): "電気自動車充電器",
    (0x02, 0xA3): "照明システム",
    (0x02, 0xA4): "拡張照明システム",
    (0x02, 0xA5): "マルチ入力PCS",
    (0x02, 0xA6): "ハイブリッド給湯機",
    (0x02, 0xA7): "周波数制御",
    (0x03, 0xB7): "冷凍冷蔵庫",
    (0x03, 0xB9): "クッキングヒータ",
    (0x03, 0xBB): "炊飯器",
    (0x03, 0xCE): "業務用ショーケース",
    (0x03, 0xD3): "洗濯乾燥機",
    (0x03, 0xD4): "業務用ショーケース向け室外機",
    (0x05, 0xFD): "スイッチ(JEM-A/HA端子対応)",
    (0x05, 0xFF): "コントローラ",
    (0x06, 0x02): "テレビ",
}

# Common EPC names shared by many classes (class-specific names will come
# with the spec dataset; the node-profile ones below are confirmed from the
# reference implementation).
EPCS: dict[int, str] = {
    0x80: "動作状態/ON-OFF（クラス依存）",
    0x81: "設置場所(?)",
    0x88: "異常発生状態(?)",
    0x89: "異常内容(?)",
    0x9D: "状変アナウンスプロパティマップ",   # confirmed (MRA nodeProfile)
    0x9E: "Setプロパティマップ",             # confirmed (MRA nodeProfile)
    0x9F: "Getプロパティマップ",             # confirmed (MRA nodeProfile)
    0xD5: "自ノードインスタンス通知(?)",
    0xD6: "自ノードインスタンスリストS",      # confirmed (MRA nodeProfile)
    0xD7: "自ノードクラスリストS(?)",
}


def class_group_name(code: int) -> str:
    return CLASS_GROUPS.get(code, f"クラスグループ(0x{code:02x})")


def class_name(group: int, code: int) -> str:
    return CLASS_CODES.get((group, code), f"クラス(0x{group:02x}{code:02x})")


def epc_name(epc: int) -> str:
    return EPCS.get(epc, f"EPC(0x{epc:02x})")
