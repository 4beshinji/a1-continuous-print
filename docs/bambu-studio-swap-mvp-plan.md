# Bambu Studio公式認証＋TL-Swap交換MVP

この文書は `a1swap` 検証器を実装した際の旧計画です。現在はファイル／フォルダ入力の
`a1print` LANキューを追加しています。現行の入口・制限は [README](../README.md) を参照してください。

## Summary

- Bambu Studioでスライス・認証・クラウド送信・監視・次ジョブ開始を行い、通常ジョブのEND G-codeによるプレート排出・次プレート装填だけを自動化する。
- Handy、独自MQTT/FTPS、常駐PC、ジョブキュー、次ジョブ自動開始、ダミー排出ジョブは対象外とする。

## Implementation Changes

### Bambu Studioプリセット

- 初期検証版はBambu Studio 2.7.1.62。バージョン番号の完全一致では制限せず、exportの内容を検証する。
- 公式A1プリセットをUIで複製し、次の派生プリセットを作る手順を提供する。
  - `Bambu Lab A1 0.2 nozzle - TL-Swap`
  - `Bambu Lab A1 0.4 nozzle - TL-Swap`
  - `Bambu Lab A1 0.6 nozzle - TL-Swap`
  - `Bambu Lab A1 0.8 nozzle - TL-Swap`
- 公式Machine end G-codeを変更せず、`M1002 set_gcode_claim_speed_level : 0`直後、完了音と`M18 X Y Z`の前へ、BEGIN/END番兵付きのA1フルサイズ用マクロを挿入する。
- Import用固定プリセットは配布しない。Studio更新後は最新公式プリセットから派生プリセットを再作成し、検証をやり直す。
- 最終プレートを残す場合は未変更の公式Standardプリセットを選択する。

### 製品とCLI

- プロジェクトを`a1swap`へ再定義し、既存FTPS/MQTT/OrcaSlicer制御、接続設定、`paho-mqtt`依存、キュー実行CLIを製品経路から削除する。ユーザーのgitignoredな`config.toml`は削除しない。
- 公開CLIを読み取り専用の次のインターフェースへ置き換える。

  ```text
  a1swap verify FILE [FILE ...]
  ```

- `.gcode`と`.gcode.3mf`を受け付け、アーカイブでは全`Metadata/plate_<N>.gcode`を検査する。ファイルの変更、ネットワーク通信、認証情報の読込みは行わない。
- 各プレートについて以下をfail-closedで検証する。
  - `printer_model = Bambu Lab A1`
  - nozzle variantが`0.2/0.4/0.6/0.8`
  - BEGIN/END番兵とマクロ本体が正確に1組
  - ベッド・ホットエンド停止後にマクロが存在
  - 指定アンカー後、完了音・`M18`前という実行順
  - `Y266`、`Y-2`、`G380`、`M211 X0 Y0 Z0`を含む正規マクロ
  - Studioバージョン記録の整合性と公式Machine end G-code基底の互換性
- 終了コードは`0=全プレート適合`、`1=安全検証不適合`、`2=入力形式・読込みエラー`とし、プレート別の判定理由を表示する。

### ドキュメントと安全境界

- READMEを「Bambu Studioで派生プリセット作成→テストスライスをexport→`a1swap verify`→公式クラウドから印刷」という手順へ全面更新する。
- TL-Swapガイドへ、Studio更新時の再作成、全ノズル設定、最終プレートの残し方、実機プリフライトを記載する。
- 「物理的な造形失敗でもプリンタが正常終了すれば交換マクロは実行される」ことを明記し、無人失敗検知を保証しない。
- 多色・AMS Liteは対応範囲とするが、Bambu Studio公式のフィラメント割当てだけを使用し、独自マッピング処理は実装しない。

## Test Plan

- pytestで、4ノズル径、raw G-code、単一・複数プレート3MF、正常な実行順をパラメータ化して検証する。
- 欠落・重複番兵、改変マクロ、A1 mini、未知ノズル、アンカー不在、ヒーター停止前、`M18`後、破損ZIP、G-codeなしを拒否する。
- 旧MQTT/FTPSコードと依存がなく、テスト中にネットワークアクセスしないことを確認する。
- Bambu Studio 2.7.1.62で各ノズルの最小モデルをスライスし、export結果がCLI検証を通ることを確認する。
- 実機では各ノズルで少なくとも1回、多色AMS Liteで1回、0.4mmで10回連続の排出・装填試験を有人で行う。
- 途中キャンセル時に交換が走らないこと、Standardプリセットでは最終プレートが残ることを確認する。
- 高さ120mmから段階的に物理クリアランスを測り、十分な余裕を持つ正式上限を決定する。正式上限超過から256mmまでは「有人実験のみ」とし、保証対象にしない。

## Assumptions and Defaults

- 対象はBambu Lab A1フルサイズ＋Trianglelab TL-Swapであり、A1 miniは拒否する。
- マクロはキット付属のベンダー版を変更せず、追加冷却待ちはMVPでは設けない。
- 通常運用はBambu Studioだけで完結し、検証CLIはプリセット作成時とStudio更新時に必須とする。
- HandyはMVP非対応。将来対応では、再印刷時にもカスタムEND G-codeが保持されることを別途実証する。
- 既存CLI削除は破壊的変更としてバージョンを`0.2.0`へ上げ、旧機能はGit履歴からのみ参照可能とする。
