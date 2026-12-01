# escape=`
# Учебная платформа 1С:Предприятие для Windows в Server Core — исполнение категории B без хоста.
# Дистрибутив НЕ редистрибутируется: каждый скачивает сам (online.1c.ru/catalog/free/learning.php,
# «Платформа 1С:Предприятие 8.x, учебная версия … (Windows)»), распаковывает zip и собирает образ
# с каталогом распаковки как контекстом:
#
#   docker build -t prism-onec-training:8.5.4.2072 -f docker/onec-training.windows.Dockerfile <каталог dist>
#
# Две стадии: в первой MSI ставится и отрабатывает, во вторую переезжает только каталог платформы —
# 700 МБ дистрибутива в слоях итогового образа не остаются.
FROM mcr.microsoft.com/windows/servercore:ltsc2025 AS install

SHELL ["powershell", "-NoLogo", "-NoProfile", "-Command", "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue';"]

COPY . C:\dist

# Учебная версия ставится НЕ как обычная: 32-битная, в C:\Program Files (x86)\1cv8t\<версия>\bin,
# исполняемые файлы 1cv8t.exe / 1cv8ct.exe / 1cv8st.exe (проверено на 8.5.4.2072, 01.12.2026).
# FileVersion — ядро платформы, DEF_RU — язык по умолчанию, RU/FileVersion_RU — русские ресурсы интерфейса
# (*_ru.res). Без них платформа говорит по-английски, а харнесс разбирает её сообщения по-русски: шаблон
# ошибок компиляции «{ОбщийМодуль.КодКандидата.Модуль(…)}» (ось S) и маркеры metrics/error_taxonomy.yaml
# (ось P) молча перестают срабатывать. Ветку языков ставит ТОЛЬКО пара ADDLOCAL + LANGUAGES=RU: одним
# ADDLOCAL она остаётся Absent (проверено 01.12.2026). HASP не нужен учебной версии и в контейнере не встанет.
RUN $msi = Get-ChildItem C:\dist -Filter '1CEnterprise 8*.msi' | Select-Object -First 1; `
    if (-not $msi) { throw 'В контексте сборки нет 1CEnterprise 8*.msi — передай каталог распаковки дистрибутива' }; `
    $p = Start-Process msiexec.exe -Wait -PassThru -ArgumentList @('/i', ('\"{0}\"' -f $msi.FullName), '/qn', '/norestart', `
        'TRANSFORMS=1049.mst', 'ADDLOCAL=FileVersion,DEF_RU,RU,FileVersion_RU', 'LANGUAGES=RU', 'HASPInstall=no', '/l*v', 'C:\msi.log'); `
    if ($p.ExitCode -ne 0) { Get-Content C:\msi.log -Tail 60; throw \"msiexec: код $($p.ExitCode)\" }; `
    $exe = Get-ChildItem 'C:\Program Files (x86)\1cv8t' -Recurse -Filter 1cv8t.exe | Select-Object -First 1; `
    if (-not $exe) { throw '1cv8t.exe после установки не найден' }; `
    if (-not (Get-ChildItem $exe.DirectoryName -Filter '*_ru.res')) { throw 'русские ресурсы (*_ru.res) не установлены' }; `
    $exe.FullName

# framet.dll (компонент frame) импортирует oledlg.dll, а в Server Core её нет. Без неё платформа на старте
# показывает MessageBox «Error loading component frame: 126» — в контейнере он НЕВИДИМ, нажать некому, и любой
# пакетный запуск (CREATEINFOBASE, DESIGNER) висит бесконечно без журнала (разобрано 01.12.2026). Берём DLL
# из полного образа Windows Server той же сборки (ltsc2025): официальный источник, не копия с хоста.
# Нужна 32-битная (SysWOW64) — учебная платформа 32-битная.
FROM mcr.microsoft.com/windows/server:ltsc2025 AS oledlg

FROM mcr.microsoft.com/windows/servercore:ltsc2025

COPY --from=install ["C:/Program Files (x86)/1cv8t", "C:/Program Files (x86)/1cv8t"]
COPY --from=oledlg ["C:/Windows/SysWOW64/oledlg.dll", "C:/Windows/SysWOW64/oledlg.dll"]

# Ось O категории B меряется техжурналом: харнесс кладёт logcfg.xml в <версия>\bin\conf на сеанс замера
# (harness/execute/onec/local_perf.py). Харнесс работает под ContainerUser — ему нужна запись туда.
# Только этот каталог, не весь Program Files (S-1-5-32-545 = BUILTIN\Users).
SHELL ["powershell", "-NoLogo", "-NoProfile", "-Command", "$ErrorActionPreference = 'Stop';"]
RUN $conf = Join-Path (Get-ChildItem 'C:\Program Files (x86)\1cv8t' -Recurse -Filter 1cv8t.exe | Select-Object -First 1).DirectoryName 'conf'; `
    New-Item -ItemType Directory -Force $conf | Out-Null; `
    icacls $conf /grant '*S-1-5-32-545:(OI)(CI)M' | Out-Null; `
    if ($LASTEXITCODE -ne 0) { throw \"icacls: код $LASTEXITCODE\" }
