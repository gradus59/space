# Self-hosted редактор draw.io для раздела «Диск» (embed-режим, docs/disk.md).
# Скачивает официальное веб-приложение (github.com/jgraph/drawio, Apache 2.0) и распаковывает
# в vendor/drawio/ только runtime-подмножество: prod-сборку js, стили, иконки фигур, языки en/ru.
# Dev-исходники, Atlassian-интеграции и шаблоны (~75 МБ) не копируются.
# Запуск: powershell -File data\core\server\static\vendor\get-drawio.ps1  [ревизия]
param([string]$Rev = "f411a11f4f6b8994d869bdbc45f4d4d9e2284f34")  # master 2026-11-17

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"   # IWS с прогрессом качает в разы медленнее
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$dst = Join-Path $here "drawio"
$work = Join-Path ([IO.Path]::GetTempPath()) "drawio-$Rev"
$zip = "$work.zip"

if (Test-Path $work) { Remove-Item -Recurse -Force $work }
Invoke-WebRequest "https://codeload.github.com/jgraph/drawio/zip/$Rev" -OutFile $zip
New-Item -ItemType Directory -Force -Path $work | Out-Null
# bsdtar из Windows читает zip быстро; tar.exe из Git (GNU) — нет, поэтому явный путь с фолбэком
$bsdtar = "C:\Windows\System32\tar.exe"
if (Test-Path $bsdtar) { & $bsdtar -xf $zip -C $work }
else { Expand-Archive $zip $work }
$web = Join-Path $work "drawio-$Rev/src/main/webapp"
if (-not (Test-Path (Join-Path $web "js/app.min.js"))) { throw "не похоже на webapp draw.io: $web" }

if (Test-Path $dst) { Remove-Item -Recurse -Force $dst }
New-Item -ItemType Directory -Force -Path "$dst/js", "$dst/resources" | Out-Null

# корень: страница приложения + иконки
Copy-Item "$web/index.html", "$web/favicon.ico", "$web/shortcuts.svg" $dst
# prod-сборка: загрузчики (bootstrap/main/Pre/PostConfig) + ядро app.min.js, которое само
# дотягивает shapes-14-6-5 / stencils / extensions; остальное — ленивые модули (plantuml, mermaid,
# elk, orgchart, gliffy, vsd...) плюс библиотеки. Выкидываем только мёртвое для нас.
Copy-Item "$web/js/*" "$dst/js/" -Recurse -Exclude `
  @("integrate.min.js", "viewer-static.min.js", "viewer.min.js", "embed.dev.js",
    "export.js", "export-init.js", "open.js", "clear.js", "diagramly", "grapheditor", "onedrive")
# просмотрщик .drawio без редактора (disk/templates/view.html): тот же релиз, лежит рядом с drawio/,
# в git не попадает — как и сам drawio/
Copy-Item "$web/js/viewer-static.min.js" (Join-Path $here "viewer-static.min.js") -Force
# стили grapheditor + темы + шрифты; иконки фигур сайдбара; картинки приложения
foreach ($d in "styles", "img", "images", "stencils", "math4", "plugins", "connect") {
  Copy-Item (Join-Path $web $d) $dst -Recurse
}
# mxGraph дотягивает свои css и gif-иконки в рантайме (dev-исходники mxgraph/ не нужны)
New-Item -ItemType Directory -Force -Path "$dst/mxgraph" | Out-Null
Copy-Item "$web/mxgraph/css", "$web/mxgraph/images" "$dst/mxgraph/" -Recurse
# языки: английская база + русская (остальные 30+ не копируем; фолбэк — английский)
Copy-Item "$web/resources/dia.txt", "$web/resources/dia_ru.txt" "$dst/resources/"

Remove-Item -Recurse -Force $work, $zip
"{0:N1} МБ в {1}" -f ((Get-ChildItem $dst -Recurse -File | Measure-Object Length -Sum).Sum / 1MB), $dst
