# アニコメ（AniKome）

ニコニコ コメント保存ツール。

ニコニコ動画のコメントを取得して ASS 字幕に変換し、手元の動画ファイルと同じ名前で保存する Windows 向け GUI ツールです。
動画のタイトルとファイル名から「作品名＋話数」を読み取って自動で照合します。

## 必要なもの
- Windows 10 / 11
- [uv](https://docs.astral.sh/uv/)（コメント取得用の Python などを自動で用意します。EXE 版でも必要です）
- [nndownload](https://github.com/AlexAplin/nndownload)（コメント取得）
- [NicoConvAss](https://vb45wb5b.seesaa.net/#nicoconvass)（コメント XML → ASS 変換。Windows 用フリーソフト）
- Firefox（ニコニコにログインしておく）

## インストール
1. [Releases](https://github.com/nonakaAI-0608/AniKome/releases/latest) から EXE 版（`AniKome_vX.Y.Z_exe.zip`）をダウンロードして展開します。
   Python で動かす場合は、同じページの「Source code (zip)」を使います。
2. uv をインストールします（PowerShell）。コメントの取得に使うため、EXE 版でも必要です：
   ```powershell
   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
   ```
3. nndownload を GitHub から ZIP でダウンロードして任意のフォルダに展開します。
   依存ライブラリ（nndownload の `requirements.txt`）は、コメント取得時に uv が自動で用意します。
4. NicoConvAss を https://vb45wb5b.seesaa.net/#nicoconvass からダウンロードし、任意のフォルダに展開します。
5. EXE 版は `アニコメ.exe`、ソース版は `起動.vbs` をダブルクリックして起動します（ソース版の起動失敗時は `startup.log` を確認）。
6. 初回は画面上で次の3つを指定します（`settings.json` に保存されます）。
   - nndownload の `nndownload.py`
   - `NicoConvAss.exe`
   - 動画のフォルダ（ASS の保存先）

## 使い方
- **アニメ**: 「公式チャンネルの動画だけ」をオンにしてフォルダをドロップすると、フォルダ名で検索します。
  「一致した動画の字幕を保存」で、手元にある話だけをまとめて保存します。
- **ニコニコから保存した動画**: アニメ用のチェックを2つともオフにしてフォルダをドロップすると、
  ファイル名の末尾にある動画ID（`sm〜` など）でまとめて検索し、一括で保存できます。

詳しい操作・照合ルールは [README.txt](README.txt) を参照してください。
作業中のファイルは `work/` に作られ、保存に成功すると自動で削除されます。

## ライセンス
MIT License（[LICENSE](LICENSE)）。nndownload・NicoConvAss はそれぞれの作者のライセンスに従います（このリポジトリには含みません）。
ニコニコ動画の利用規約を守って使用してください。
