# elgawa — Home Assistant アドオンリポジトリ

Home Assistant の **設定 → デバイスとサービス → アドオン → アドオンストア → 右上メニュー → リポジトリ** からこのリポジトリ URL を追加すると、ストアに **「elgawa — ECHONET Lite 縁側」** アドオンが表示されます。

## リポジトリ構成とミラー同期

アドオンリポジトリは **Git リポジトリとして到達可能**（GitHub / GitLab / 任意の Git サーバー）である必要があります。本プロジェクトではブリッジ本体ソースと同一リポジトリ内にアドオンフォルダ（`elgawa/`）を配置しています。ソースを変更した際はコミット前に以下を実行してください。

```bash
python tools/addon_sync.py
```

これにより `src/elgawa` が `elgawa/rootfs/opt/bridge/src/elgawa/` へミラーされます（外部 `pip` 依存ゼロ）。`python tools/addon_sync.py --check` を使うと、ファイルを書き換えずにミラーが最新かどうかを検査できます。

## 公式参照データ（MRA・メーカーコード表）の扱い

`data/` 配下の公式参照データ（MRA データセットおよびメーカーコード表、© KAIT / ECHONET コンソーシアム）は第三者著作物のため、Git リポジトリにもコンテナイメージにも同梱しません。

- **初回起動時の自動取得**: 起動時に永続領域 `/data/mra`（MRA）および `/data/mfr/list_code.xlsx`（メーカーコード表、`ELGAWA_MFR_XLSX`）が未配置であれば、公式配布元から自動取得して即座に読み込みます（オフライン時は警告のみで継続）。
- **実行時自動更新**: `addon-config` が `[mra]` の既定設定を注入するため、起動時に公式ページを確認して新しい版があれば永続領域 `/data/mra` へダウンロードします（検索ディレクトリ内の最新版は**次回起動時**に適用）。
- Home Assistant のブリッジ機器上に作成される `update` エンティティ「MRA 版」から、インストール済み版・最新版の確認および再チェックを実行できます。

## 動作仕様

- **ネットワーク**: ホストネットワーク（`host_network: true`）で動作します（ECHONET Lite のマルチキャスト `224.0.23.0` と UDP `3610` で LAN に直接到達するため）。
- **MQTT ブローカー**: `services: [mqtt:need]` を宣言しています。サイト設定で別のブローカーを指定しない限り、Mosquitto アドオンのサービスエイリアス `core-mosquitto` へ接続します。
- **永続化とバックアップ**: デバイスレジストリは `/data/registry.sqlite3` に保存され、Home Assistant のバックアップ対象になります（`backup: cold` により SQLite の整合性を保持）。
- **設定**: 単一の `config_toml` オプションにスタンドアロン版と同一の `config.toml` をそのまま記述できます。

詳細な導入・移行手順は [docs/haos-addon.md](../docs/haos-addon.md) を参照してください。
