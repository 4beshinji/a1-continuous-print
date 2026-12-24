# Agent向けバックグラウンド実行と引き継ぎ

入力・回数・AMS割当て・既存キューの確認は、先に [READMEのAgent手順](../README.md#agentから印刷を依頼されたとき) に従います。
以下はスライス済み3MFの新規依頼を、Agentのツール呼出し終了後も継続するための起動例です。
**起動例の実行は実機印刷を開始します。既存キューの引き継ぎでは、起動せずイベントを読んでください。**

## 3MF内のメタデータを読む

以下はオフラインの読取りだけで、入力を変更しません。使用量配列の1要素目がプロジェクトのフィラメント1です。
`estimated_seconds` が `null` なら時間不明として扱います。この読取り自体は通常印刷の検証の代わりにはなりません。

```bash
uv run --locked python - <<'PY'
import json
import re
from zipfile import ZipFile

from a1print.filament import read_filament_usage
from a1print.preview import estimated_seconds

with ZipFile("example.gcode.3mf") as archive:
    plates = [name for name in archive.namelist()
              if re.fullmatch(r"Metadata/plate_\d+\.gcode", name)]
    for name in sorted(plates, key=lambda n: int(re.search(r"plate_(\d+)", n)[1])):
        text = archive.read(name).decode("utf-8-sig")
        metadata = [line for line in text.splitlines() if re.match(
            r";\s*(filament_type|filament_colour|nozzle_temperature)\s*=", line)]
        print(json.dumps({
            "plate": name, "usage_mm": read_filament_usage(text),
            "estimated_seconds": estimated_seconds(text), "metadata": metadata,
        }, ensure_ascii=False))
PY
```

使用番号と `Metadata/slice_info.config` のIDの照合は、AMS指定での `a1print` の準備・検証でも行います。
材料名・色の一致だけでは残量や物理的な装填状態までは分かりません。

## 新しいキューを1回だけ起動する

リポジトリのルートから実行します。`source`、`copies`、`mapping` を確認済みの依頼に合わせて編集します。
この例はREADMEの2プレートを2回、合計4印刷する指定です。素材・割当ては別のファイルへ流用しません。
`uv` のキャッシュが実行環境で書込み不可の場合だけ、書込み可能な場所を `UV_CACHE_DIR` に指定します。
プリンター接続に追加権限が必要な環境では、この起動処理に適用してください。

収集プロセスとワーカーを `start_new_session=True` で切り離し、標準入出力をツールから外します。
イベントは所有者だけがアクセスできるUnixソケットのメモリ収集プロセスに送ります。
実行メモは起動ごとに異なる `plates/agent-<ID>.json` に保存し、そのパスを次Agentへ渡します。
実行メモは復旧台帳でも二重起動防止ロックでもありません。起動前の既存キュー確認は別途必要です。

```bash
uv run --locked python - <<'PY'
import json
import subprocess
import time
import uuid
from pathlib import Path

from a1print.events import event_request

root = Path.cwd()
source = (root / "example.gcode.3mf").resolve()
copies = 2
mapping = "-1,-1,2,3"
if not source.is_file():
    raise SystemExit("input file missing")

token = uuid.uuid4().hex[:12]
socket_path = Path("/tmp") / f"a1print-{token}.sock"
manifest_path = root / "plates" / f"agent-{token}.json"
manifest_path.parent.mkdir(parents=True, exist_ok=True)
args = [str(source)] * copies + [
    f"--ams-mapping={mapping}", "--event-socket", str(socket_path), "--start",
]
manifest = {
    "source": str(source), "copies": copies,
    "ams_mapping": [int(v) for v in mapping.split(",")],
    "event_socket": str(socket_path), "args": args,
}
# ワーカー起動前に引き継ぎ先を確保する。
with manifest_path.open("x", encoding="utf-8") as stream:
    json.dump(manifest, stream, ensure_ascii=False, indent=2)

collector = subprocess.Popen(
    ["uv", "run", "--locked", "python", "-m", "a1print.events",
     "--socket", str(socket_path)],
    cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL, start_new_session=True,
)
manifest["collector_pid"] = collector.pid
manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
for _ in range(50):
    if collector.poll() is not None:
        raise SystemExit("event collector failed; no queue started")
    if socket_path.exists():
        event_request(socket_path, {"action": "snapshot", "limit": 0})
        break
    time.sleep(0.1)
else:
    collector.terminate()
    raise SystemExit("event collector not ready; no queue started")

# queue_exitはこのラッパーが追加する終了イベント。標準CLIにはない。
runner = """
import sys
from pathlib import Path
from a1print.events import event_request
from a1print.orchestrator import main

code = main(sys.argv[2:])
event_request(Path(sys.argv[1]), {
    "action": "append", "record": {"event": "queue_exit", "exit_code": code},
})
sys.exit(code)
"""
worker = subprocess.Popen(
    ["uv", "run", "--locked", "python", "-c", runner, str(socket_path), *args],
    cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL, start_new_session=True,
)
manifest["worker_pid"] = worker.pid
manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
print(manifest_path)
print(json.dumps(manifest, ensure_ascii=False, indent=2))
PY
```

これはシェルからの切り離しであり、PCの再起動・スリープや実行環境による子プロセスの終了を防ぐものではありません。
起動出力が途切れた場合も、残った実行メモ・プロセス・イベントを先に確認します。
`worker_pid` が未記録でも、起動後のメモ保存に失敗した可能性があります。起動例を再実行しないでください。
異常終了では `queue_exit` が出ない場合もあります。

## 次Agentが読む情報

起動で表示された実行メモのパスを使います。以下の処理はローカルのイベントを読むだけです。

```bash
uv run --locked python - <<'PY'
import json
from pathlib import Path
from a1print.events import event_request

manifest_path = Path("plates/agent-<起動時のID>.json")
manifest = json.loads(manifest_path.read_text())
print(json.dumps(manifest, ensure_ascii=False, indent=2))
snapshot = event_request(Path(manifest["event_socket"]),
                         {"action": "snapshot", "limit": 100})
print(json.dumps(snapshot, ensure_ascii=False, indent=2))
PY
```

`latest_status` は間引き前の最新状態を保持し、`events` は主に遷移と10分ごとの状態を保持します。
両方とも最大5 MBのメモリ内にあり、収集プロセスの終了・PC再起動で失われます。
`limit` は0〜1000件で、0件でも `latest_status` は取得できます。
ソケットが失われてもワーカーが印刷・監視を継続している場合があります。
イベント送信の失敗では印刷処理を止めない設計なので、読取り不可を印刷失敗・未投入の証拠にしてはいけません。

プロセス確認には、例えば `ps -eo pid,ppid,etimes,comm,args` を使い、実行メモのPIDとコマンドを照合します。
`worker_pid` は `uv` のPIDで、実際のPythonワーカーはその子プロセスです。
PIDは再利用されるので番号だけで生存・停止を判断しないでください。
新しい実機状態が必要なら `uv run --locked a1print --status` で読み取ります。
Unixソケットの読取りにも、環境によりホスト側へのアクセス権限が必要です。

## 開始・終了・結果不明を区別する

`prepared` の `output_dir`・`jobs` を読み、今回の実行ID、件数、順番、アーカイブ、プレート、AMS割当てを特定します。
各送信前にはアプリが準備済みアーカイブのSHA-256を照合します。準備済みのファイルや公式Swapを編集しません。
再予約で特定プレートを扱う場合も元のアーカイブ・ハッシュ・選択プレートを保持します。

`starting` は命令送信の直前、対象ジョブ名の `PREPARE` / `SLICING` は開始準備、`RUNNING` は実行中です。
報告時は確認できた状態をそのまま伝えます。`PREPARE` だけで「造形中」「完了」と伝えません。
前ジョブの `FINISH` や100%は今回の完了根拠にせず、対象ジョブの `finished` を確認します。
途中Swapは別ジョブであり、印刷の完了だけではSwapの成功を意味しません。
この起動例でのキュー全体の正常終了は `queue_exit` の `exit_code: 0` で確認します。
これらはテレメトリ上の終了で、造形品質やプレートの物理的な装填成功の確認とは別です。

開始未確認、`PAUSE`、エラー、別ジョブ検出、監視復旧失敗の場合は後続へ進みません。
ログがない、ソケットがない、ワーカーが終了した、という理由で印刷・Swapを再送しないでください。
既存ワーカーが動いている間に別のCLI・GUI・Studioから投入したり、キュー監視の実装を更新したりしません。
結果不明なら実機の結果を確認し、完了済み・未投入・不明を分けて残りの依頼を判断します。
CLIにはGUIの `recovery.json` に相当する永続的な実行結果保存・自動復元はありません。

引き継ぎには次を残します。ローカルの実行メモや生成3MF、認証情報はコミットしません。

- 入力パス、回数、プレート列、印刷件数、AMS割当て、速度指定、最終Swapの有無。
- 実行メモのパス、イベントソケット、収集プロセスとワーカーのPID。
- `prepared.output_dir` と実行ID、現在の `index`・対象ジョブ名、最後に確認した状態と日時。
- 印刷とSwapそれぞれの完了範囲、結果不明の範囲、次は読取り確認から始めること。

収集プロセスはワーカー終了後も残ります。終了結果を確認して必要な引き継ぎを残してから終了します。
ワーカーや収集プロセスを終了しても、実機の印刷はキャンセルされません。
