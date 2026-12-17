# MANIA

MANIA анализирует существующие молекулярные траектории и сохраняет контакты, сети и структурные измерения. MANIA analyzes existing molecular trajectories and records contacts, networks and structural measurements.

**[Русский](#ru-start) · [English](#en-start)**

<a id="ru-start"></a>
## Русский

[Установить](#ru-install) → [Проверить входы и первые кадры](#ru-check) → [Обработать все кадры](#ru-all) → [Прочитать результаты](#ru-results) · [Подготовка координат](#ru-prepared) · [Выбор методов](#ru-methods) · [Вторая траектория](#ru-repeat) · [Устранение ошибок](#ru-help) · [English](#en-start)

<a id="ru-install"></a>
### Установить MANIA и проверить сборку

Для готовой траектории GROMACS нужны файл запуска с топологией (TPR) и один файл координат — сжатый XTC или TRR с координатами. Откройте Bash в **новой доступной для записи родительской папке** в Linux или WSL (подсистеме Windows для Linux). Нужны Git, GNU coreutils и sed, Python 3.12 с `venv` и pip, доступ к GitHub и индексу пакетов Python, место для окружения, входов и результатов. Метаданные пакета требуют Python ≥3.11. В примере используются Python 3.12 и совместимые бинарные пакеты wheel. Базовая установка включает NumPy, Pydantic и PyYAML, дополнение `md` добавляет модуль чтения координат. MDAnalysis самостоятельно читает файлы GROMACS. Исполняемый файл `gmx` понадобится только для необязательной внешней подготовки.

**Как вставлять команды.** Вставляйте по одному блоку целиком, включая внешние фигурные скобки, если они есть. Дождитесь запроса в терминале и только потом вводите ответ. Скобки помогают Bash отличить команды от ответов при многострочной вставке. Чтобы при ошибке проверки остаться в исходном терминале, предварительно запустите в нём отдельную оболочку командой `bash -i`. Продолжайте работу в ней.

В ответ на запрос нажмите **Enter**, чтобы установить текущую ветку `main`. Для воспроизведения прежней сборки начните в другой новой папке и введите полный идентификатор коммита Git (SHA) из сохранённого `source-revision.txt`. Выполните блок целиком. Он создаст рядом `MANIA/` (исходники) и `venv/`, запишет ревизию и установит обычный wheel. Ожидайте `No broken requirements found.`, путь к команде `mania` в окружении, `mania 0.2.0`, путь импорта внутри `venv/` и MDAnalysis `2.10.0` с модулями чтения TPR/XTC/TRR. При ошибке проверки оболочка остановится.

```bash
{
set -euo pipefail
set -C
export MANIA_SESSION="$(pwd -P)"
unset PYTHONPATH PYTHONHOME
export PYTHONNOUSERSITE=1
test ! -e MANIA
test ! -e venv
git clone --branch main https://github.com/2Myaka2/MANIA.git MANIA
read -r -p 'SHA (Enter = main): ' revision
if [[ -n "$revision" ]]; then
    [[ "$revision" =~ ^[0-9a-f]{40}$ ]]
    git -C MANIA switch --detach "$revision"
    test "$(git -C MANIA rev-parse HEAD)" = "$revision"
fi
git -C MANIA rev-parse HEAD > source-revision.txt
cat source-revision.txt
python3.12 -m venv venv
source venv/bin/activate
(cd MANIA && python -m pip install ".[md]")
python -m pip check
python -m pip list --format=freeze > installed-versions.txt
command -v mania
test "$(command -v mania)" = "$VIRTUAL_ENV/bin/mania"
mania --version
python -I -B - <<'PY'
import hashlib, sys
from pathlib import Path
from importlib.metadata import version
import mania, MDAnalysis
from MDAnalysis.coordinates import XTC, TRR
from MDAnalysis.topology.TPRParser import TPRParser

def hashes(root):
    return {p.relative_to(root): hashlib.sha256(p.read_bytes()).digest()
            for p in root.rglob("*.py")}

installed = Path(mania.__file__).resolve().parent
assert installed.is_relative_to(Path(sys.prefix).resolve())
assert version("mania-wania") == mania.__version__ == "0.2.0"
assert hashes(installed) == hashes(Path("MANIA/src/mania"))
print(sys.version, installed, MDAnalysis.__version__,
      TPRParser.__name__, XTC.XTCReader.__name__, TRR.TRRReader.__name__)
PY
}
```

Дистрибутив называется `mania-wania==0.2.0`, для импорта Python и в интерфейсе командной строки (CLI) используется `mania`. Один номер версии встречается у нескольких ревизий. Проверка сравнивает каждый установленный Python-файл ядра с исходниками. Сохраните SHA и `installed-versions.txt`. Для численного воспроизведения также сохраните исходные файлы зависимостей с контрольными суммами, сборку Python, платформу и численные библиотеки. [Воспроизводимость](docs/rus/reproducibility.md#environment)

<a id="ru-check"></a>
### Проверить входы и спланировать пробный расчёт

Оставьте тот же сеанс Bash. Из родительской папки установки создайте **новую** рабочую папку. После команд вы окажетесь в `analysis-01/`. При желании можно отдельно выполнить [проверку на комплектном примере](#ru-smoke).

```bash
cd "$MANIA_SESSION"
mkdir analysis-01
cd analysis-01
```

<a id="ru-input-copy"></a>

В пустой рабочей папке введите **буквальные абсолютные пути** к своему TPR (входному файлу GROMACS с топологией) и одной траектории. Выберите `xtc` для сжатых координат или `trr` для TRR с координатами на каждом запрашиваемом кадре. Вставляйте пути без кавычек в ответ на приглашения. Команды скопируют файлы в `input/` и запишут выбранный путь в `raw-path.txt`. Дальнейшие блоки подходят для обоих вариантов.

```bash
{
mkdir input
read -r -e -p 'TPR: ' tpr_file
read -r -p 'xtc / trr: ' fmt
[[ "$fmt" = xtc || "$fmt" = trr ]]
read -r -e -p 'XTC / TRR: ' traj_file
[[ "$tpr_file" = /*.tpr && "$traj_file" = /*."$fmt" ]]
cp --reflink=auto -- "$tpr_file" input/topol.tpr
cp --reflink=auto -- "$traj_file" "input/trajectory.$fmt"
printf '%s\n' "input/trajectory.$fmt" > raw-path.txt
}
```

Проверьте записи программы, которая записала или экспортировала траекторию. TPR должен описывать **те же атомы в том же порядке**, что и каждый массив координат. Если удалены вода или ионы, получите соответствующую топологию и точную упорядоченную выборку экспорта. Равные количества атомов не выявляют перестановку. Остановитесь, если порядок или совместимость версии топологии установить не удалось. Части одной непрерывной записи перечисляйте по порядку, без перекрытий, например `trajectories: [input/part01.xtc, input/part02.xtc]`. Для каждой части сверьте атомы, времена и границы перезапусков с исходными записями. До интерпретации непрерывного ряда разберитесь с повторными кадрами, пропусками и изменением порядка. XTC и TRR одного интервала — альтернативы. Для независимых траекторий и реплик используйте отдельные записи или рабочие папки. Приведённые команды проверки рассчитаны **на одну запись с одним файлом траектории**.

Из `analysis-01/` с активным окружением и скопированными файлами выполните блок без изменений. Он сохранит локальную проверку входа и прочитает до пяти кадров. Сверьте число кадров и атомов, время, ячейку, белковую группу и первые идентификаторы атомов со своим протоколом. До планирования выясните причину отсутствия координат, ошибки чтения или неожиданного состава группы. При полном запуске проверяются координаты всех кадров.

```bash
cat > check_input.py <<'PY'
import sys
from pathlib import Path
import MDAnalysis as mda
import numpy as np

raw = Path("raw-path.txt").read_text().strip()
u = mda.Universe("input/topol.tpr", raw)
protein = u.select_atoms("protein")
assert len(protein) and u.trajectory.n_atoms == len(u.atoms)
n = len(u.trajectory)
assert n > 0 and sys.argv[1] in ("pilot", "all")
limit = min(5, n) if sys.argv[1] == "pilot" else n
print("source frames, atoms, protein atoms/residues:", n, len(u.atoms),
      len(protein), len(protein.residues))
print("protein segments:", protein.segments.segids.tolist())
print("first protein atoms (index, segid, resid, resname, name):",
      [(a.index, a.segid, a.resid, a.resname, a.name) for a in protein[:8]])
for i in range(limit):
    ts = u.trajectory[i]
    if not ts.has_positions or not np.isfinite(ts.positions).all():
        raise ValueError(f"Missing/nonfinite coordinates at source frame {i}")
    if i == 0 or i == limit - 1:
        print("frame, time_ps, cell:", i, ts.time, ts.dimensions)
print("coordinate frames checked:", limit)
PY
python -I -B check_input.py pilot
```

**Сначала определите**, что представляют собой координаты и периодические граничные условия (PBC). Затем выберите методы для своей задачи. После этого задайте исходные кадры. Обработка всех кадров и выбор набора `full` — независимые решения.

| Что удалось установить | Как заполнить YAML | Как поступить |
| --- | --- | --- |
| Координаты действительно непериодические | `pbc.mode: nonperiodic`, содержательное `declaration`, без пути к свидетельству подготовки | Ненулевая длина стороны ячейки на проверяемом кадре противоречит заявлению даже в Exploratory. Отсутствие ячейки само по себе ничего не говорит об истории подготовки. |
| Периодические координаты подготовлены внешней программой именно для выбранного измерения | `pbc.mode: prepared`, `declaration`, `pbc.preparation_evidence_path` **и соседнее поле** `systems[].input_binding_path` | Выберите подготовленную траекторию, сохраните исходную и проверьте привязку файлов. Ниже дан [пример подготовки](#ru-prepared) с ограниченной областью применимости. |
| Периодические исходные координаты, неопределённость или обработка без достаточных свидетельств | `mode: exploratory`, `pbc.mode: unverified`, честное `declaration`, без пути к свидетельству | Координаты используются как поданы. Basic, Custom и Full отвергают такое заявление. Остановитесь, если исследовательский вопрос требует подтверждённого взаимного расположения. |

На этом маршруте MANIA не применяет поправку минимального образа, перенос в ячейку или разворачивание через границы, центрирование и сборку молекул. Разрыв белка на границе может скрыть внутримолекулярные контакты и исказить размер или смещения после совмещения. Даже две целые молекулы в разных периодических образах могут дать неверные межмолекулярные расстояния или экранирование поверхности. Сохраните ячейку и опирайтесь на фактическое происхождение координат.

<a id="ru-write-pilot"></a>

**Создайте пробный YAML.** Выполните блок из `analysis-01/` с готовым `raw-path.txt`. Он сохранит и покажет полный запрос в YAML — текстовом формате, где вложенность задаётся отступами. В блоке приведён вариант XTC. При выборе TRR на том же месте будет `trajectories: [input/trajectory.trr]`. В обоих случаях топология — `input/topol.tpr`. Минимальный Exploratory вычисляет контакты тяжёлых атомов белка с порогом **4,5 Å** (ангстрема) и статическую сеть взаимодействий остатков (RIN). Структурные измерения в запрос не входят. Если нужны другие методы, используйте этот файл как основу и до запуска перейдите к [выбору методов](#ru-methods).

```bash
sed "s|input/trajectory.xtc|$(cat raw-path.txt)|" > pilot.yaml <<'YAML'
schema_version: mania.run_config.v1
project: study-01
mode: exploratory
systems:
  - id: system-01
    trajectory_id: trajectory-01
    replica_id: replica-01
    engine: gromacs
    topology: input/topol.tpr
    trajectories: [input/trajectory.xtc]
    frames: {start: 0, max_frames: 5}
    pbc: {mode: unverified, declaration: "Подготовка координат для этого измерения не подтверждена."}
methods: {}
output: {root: results-pilot, overwrite: false}
YAML
cat pilot.yaml
```

`schema_version` выбирает закрытую схему `mania.run_config.v1` для этого маршрута GROMACS. `project` задаёт проект, `mode` — набор методов. Каждая запись `systems` содержит идентификатор системы `id`, `trajectory_id`, `replica_id`, движок `engine`, файл `topology` и упорядоченный список `trajectories`. Откройте `pilot.yaml` в текстовом редакторе, замените три идентификатора и проект на свои и сохраните в UTF-8. Укажите соответствующее исходникам `pbc.declaration`. Сохраните содержимое входных файлов, идентичности и представление координат при переходе к полному запуску. Пример повторного анализа ниже использует показанные идентификаторы. `methods: {}` оставляет настройки выбранного набора. В `frames` индексы начинаются с нуля, `stop` не включается, `stride` задаёт шаг по исходным кадрам, `max_frames` ограничивает число выбранных кадров. При наличии пяти кадров пробный запуск берёт индексы от 0 до 4.

Относительные пути YAML, включая `output.root`, отсчитываются от папки с YAML. Используйте буквальные имена или абсолютные пути Linux. Запрещены `~`, переменные, шаблоны, пути с буквой диска Windows и переходы `..`. Относительные переносимые пути в привязке отсчитываются от папки самой привязки. Все привязанные файлы должны находиться внутри неё, с разными ролями, без символических ссылок, абсолютных путей и перехода к родительской папке. Храните исходники программы, входные файлы и каждый результат раздельно. `overwrite: false` защищает существующий результат.

<a id="ru-pilot"></a>
#### Выполнить пробный расчёт и проверить его

Из `analysis-01/` с активным окружением один раз сохраните проверку результата. Она читает данные установленным модулем и независимо определяет ожидаемое число кадров из исходного запроса. Будут выведены фактические статусы, параметры, идентичность входа, число наблюдений, пути и первая строка каждой таблицы с разделителями-запятыми (CSV). Служебные записи и графы сохраняются в текстовом формате JSON (JavaScript Object Notation). Проверка счётчиков рассчитана на первые пять и на все последовательные кадры из примеров этой страницы.

<details><summary>Сохранить проверку результата в рабочей папке</summary>

```bash
cat > review.py <<'PY'
import csv, json, sys
from collections import Counter
from pathlib import Path
import MDAnalysis as mda
import yaml

cfg = yaml.safe_load(Path(sys.argv[1]).read_text())
s, = cfg["systems"]
root = Path(cfg["output"]["root"])
def read(name):
    return json.loads((root / name).read_text())
summary = read("summary.json")
mapping, = read("run_plan.json")["path_identity_map"]
print("run:", summary["run_id"], summary["status"], mapping)
assert [mapping] == summary["path_identity_map"]
identity = mapping["input_identity"]
assert (identity["project"], identity["system_id"], identity["trajectory_id"], identity["replica_id"]
        ) == (cfg["project"], s["id"], s["trajectory_id"], s["replica_id"])
if "scientific_qualification" in summary:
    q = summary["scientific_qualification"]
    print(q["scientific_validation_status"], "authoritative_release_eligible:",
          q["authoritative_release_eligible"], q["source_scopes"])
for m in summary["methods"]:
    if m["status"] != "not_requested":
        print(m["method_id"], m["status"], m["reason_code"], m["effective_parameters"])
assert summary["status"] in ("completed", "completed_with_skips")
u = mda.Universe(s["topology"], *s["trajectories"])
n = len(u.trajectory)
selector = s.get("frames", {})
assert selector in ({}, {"start": 0, "max_frames": 5})
expected = min(5, n) if selector else n
sample, = read("provenance/run_provenance.json")["sampling_by_condition"]
observed = sample["effective"]
print("expected, observed:", expected, observed)
assert (observed["source_frame_count"], observed["sampled_frame_count"],
        observed["first_source_frame_index"], observed["last_source_frame_index"]
        ) == (n, expected, 0, expected - 1)
selected = Counter((r.segid, str(r.resid), r.resname) for r in u.select_atoms("protein").residues)
for a in summary["artifact_references"]:
    path = root / a["path"]
    if a["role"] == "residue_table":
        with path.open(newline="") as f:
            exported = Counter((r["segment_id"], r["resid"], r["resname"]) for r in csv.DictReader(f))
        print("selected residues absent from table:", selected - exported)
        print("unexpected exported residues:", exported - selected)
    if path.suffix == ".csv":
        with path.open(newline="") as f:
            rows = csv.DictReader(f)
            first = next(rows, None)
            flags = {"rmsd_timeseries": ("state", "resolved"), "rg_timeseries": ("frame_passed", "true")}
            if first and a["role"] in flags:
                field, value = flags[a["role"]]
                count = int(first[field] == value) + sum(r[field] == value for r in rows)
                print(a["role"], "measured frames:", count, "of", expected)
        print(path, first)
    elif path.suffix == ".json" and "systems" in Path(a["path"]).parts:
        print(path)
PY
```

</details>

<a id="ru-run-pilot"></a>

Для пробного расчёта с неподтверждёнными координатами оставайтесь в `analysis-01/` и выполните четыре команды без изменений. Предварительный запуск проверяет схему, запрос, пути, допустимость каталога результата и доступные до расчёта предпосылки. Он не создаёт результат. Чтение траектории, полные контрольные суммы, пригодность групп и геометрия измерений проверяются позднее. Расчёт создаёт `results-pilot/`, валидация проверяет сохранённые артефакты и их привязки.

```bash
mania run --config pilot.yaml --dry-run
mania run --config pilot.yaml
mania artifacts validate --root results-pilot
python -I -B review.py pilot.yaml
```

**Остановитесь и прочитайте результат.** Ожидаются `completed` у `contacts` и `static_rin` и число наблюдений `min(5, число исходных кадров)`. Сверьте запланированные и фактические выборки, сегменты белка и идентичности остатков с нужной группой. Полный состав и статусы описаны в разделе [Чтение результатов](#ru-results). До продолжения разберите расхождение, ошибку метода, неожиданный пропуск, неверную группу, потерю кадра или противоречие в заявлении о PBC. Exploratory сохраняет `SCIENTIFIC_VALIDATION_NOT_PERFORMED`, `authoritative_release_eligible=false` и для этого запроса `PBC_UNVERIFIED`. Технический успех сохраняет эти ограничения.

<a id="ru-all"></a>
### Обработать все исходные кадры

В том же терминале останьтесь в `analysis-01/`. **Только для нового терминала:** откройте Bash в исходной родительской папке установки (там лежит `source-revision.txt`) и выполните блок без изменений. Он активирует записанное окружение и перейдёт в первую рабочую папку.

```bash
set -euo pipefail
set -C
export MANIA_SESSION="$(pwd -P)"
unset PYTHONPATH PYTHONHOME
export PYTHONNOUSERSITE=1
source venv/bin/activate
test "$(git -C MANIA rev-parse HEAD)" = "$(cat source-revision.txt)"
test "$(command -v mania)" = "$VIRTUAL_ENV/bin/mania"
mania --version
cd analysis-01
```

После проверки пробного результата выполните блок из `analysis-01/`. Он проверит координаты каждого исходного кадра, уберёт только показанную строку отбора пяти кадров, изменит каталог результата и сверит все остальные поля двух YAML. Для такой точной замены сохраните показанное написание строк `frames` и `output`. Блок покажет `all.yaml`, построит план, выполнит расчёт в новой `results-all/` и проверит результат. Для подготовленных входов или именованного набора методов используйте его [переход к полному запросу](#ru-options-all).

```bash
python -I -B check_input.py all
python -I -B - <<'PY'
from pathlib import Path
import yaml
text = Path("pilot.yaml").read_text()
selector = "    frames: {start: 0, max_frames: 5}\n"
root = "output: {root: results-pilot, overwrite: false}"
assert text.count(selector) == text.count(root) == 1
complete = text.replace(selector, "").replace(root, root.replace("pilot", "all"))
before, after = map(yaml.safe_load, (text, complete))
assert before["systems"][0].pop("frames") == {"start": 0, "max_frames": 5}
before["output"]["root"] = "results-all"
assert before == after
with open("all.yaml", "x") as f:
    f.write(complete)
PY
cat all.yaml
mania run --config all.yaml --dry-run
mania run --config all.yaml
mania artifacts validate --root results-all
python -I -B review.py all.yaml
```

<details><summary>Полный YAML для стандартного расчёта всех кадров XTC</summary>

```yaml
schema_version: mania.run_config.v1
project: study-01
mode: exploratory
systems:
  - id: system-01
    trajectory_id: trajectory-01
    replica_id: replica-01
    engine: gromacs
    topology: input/topol.tpr
    trajectories: [input/trajectory.xtc]
    pbc: {mode: unverified, declaration: "Подготовка координат для этого измерения не подтверждена."}
methods: {}
output: {root: results-all, overwrite: false}
```

Для TRR полная строка траектории — `trajectories: [input/trajectory.trr]`. В созданных и показанных запросах остаются заданные вами идентификаторы и заявление. Без `frames` используются начало 0, шаг 1, без `stop`, списка индексов и ограничения количества. Проверьте также параметры методов, особенно `sasa.frame_stride` и переопределения для системы. SASA с шагом `s` берёт позиции 0, s, 2s, … в уже выбранном ряду. У других методов сохраняются свои совокупности наблюдений. Временная RIN группирует упорядоченные уникальные индексы из принятых строк контактов, поэтому охват окон может быть меньше числа прочитанных кадров.

</details>

<a id="ru-results"></a>
### Прочитать результаты и проверить охват

Откройте `summary.json` **в только что проверенной папке результата**. Прочитайте общий статус и у каждого нужного метода `status`, `reason_code` и `effective_parameters`. Для `completed_with_skips` выясните причину каждого пропуска. `not_requested` означает отсутствие запроса на измерение. После ошибки, отмены или ожидания рецензии могут остаться читаемые файлы. Проверка целостности может успешно прочитать и зафиксированный неудачный запуск. К структурным измерениям относятся среднеквадратичное отклонение (RMSD), среднеквадратичная флуктуация (RMSF), доступная растворителю площадь поверхности (SASA) и радиус инерции (Rg).

| Путь от папки результата | Что проверить |
| --- | --- |
| `run_plan.json` → `path_identity_map`, также в `summary.json` | Сопоставьте проект, систему, траекторию и реплику с `system_token` и `trajectory_token`. Для одной записи в примере путь — `systems/s0001/t0001/`. Поле `artifact_references` в сводке перечисляет фактические роли и пути. |
| `provenance/run_provenance.json` → `sampling_by_condition[].effective` | Сверьте `source_frame_count`, `sampled_frame_count`, крайние индексы и времена (пс) с независимым чтением траектории и исходным расписанием записи. Для полного расчёта ожидаются `N` кадров, индексы `0…N−1`. Проверьте `effective_config.yaml` и счётчики отдельных методов. |
| `systems/s0001/t0001/preprocessing/` | `residue_table.csv` перечисляет исходные остатки. Сверьте `segment_id`, `resid` и `resname` по всей таблице с нужной группой. В `contact_edges.csv` отношение `contact_frame_count / total_frame_count` даёт `contact_frequency` по включённым кадрам. Единица `minimum_distance` и `mean_minimum_distance` указана в `distance_unit`. Для типизированных контактов в `protein_contact_edges.csv` есть `edge_type`, `sampled_frame_count`, `contact_freq` и `mean_dist_A`. |
| `systems/s0001/t0001/analysis/` | `graph.json` содержит узлы, рёбра, типы взаимодействий и веса. В `centrality_t0001.csv` находятся метрики узлов. Сообщества и временная RIN добавляют свои таблицы. Таблица положительных контактов может быть пустой. Число её строк не измеряет количество кадров. |
| Структурные результаты в `preprocessing/` для завершённых методов | `rmsd_timeseries.csv` даёт `state` и `rmsd_A` по кадрам. Сосчитайте строки с `state: resolved`. `rmsf_atoms.csv` содержит `rmsf_A` и `observed_frame_count` по атомам, `sasa_total_means.csv` — `mean_sasa_A2` и число наблюдений по вариантам, `rg_timeseries.csv` — `rg_value`, `rg_unit` и `frame_passed`. Проверьте фактический состав групп совмещения, оценки и поверхности в JSON измерений, а выборку и число атомов Rg — в эффективных параметрах. |

Для краткой проверки **стандартного** полного расчёта выполните блок без изменений из `analysis-01/` после валидации. Он покажет фактический размер графа и первый контакт. При проверке пилота и полного расчёта идентичности остатков в таблице сравниваются с белковой выборкой модуля чтения. Разберите отличия с учётом протокола, в том числе изолированные остатки без представительного альфа-углерода (Cα). Отсутствующая строка, пустое поле и сбой кадра не являются измеренным нулём.

```bash
python -I -B - <<'PY'
import csv, json
from pathlib import Path
root = Path("results-all")
s = json.loads((root / "summary.json").read_text())
paths = {a["role"]: root / a["path"] for a in s["artifact_references"]}
g = json.loads(paths["static_rin_graph"].read_text())
print(paths["static_rin_graph"], g["n_nodes"], "nodes,", g["n_edges"], "edges")
with paths["contact_edges"].open(newline="") as f:
    print(paths["contact_edges"], next(csv.DictReader(f), None))
PY
```

<a id="ru-methods"></a>
### Выбрать методы для своего измерения

Сначала определите состояние PBC по таблице выше. RMSD измеряет смещение относительно эталона после совмещения. RMSF измеряет разброс положений каждого оцениваемого атома относительно его среднего положения после совмещения. В Rg вклад выбранных атомов взвешивается по массе. PCA — анализ главных компонент контактных отпечатков.

| Значение `mode` | Допустимые `pbc.mode` | Что рассчитывается и при каких условиях |
| --- | --- | --- |
| `basic` | `nonperiodic`, `prepared` | Обязательны контакты тяжёлых атомов белка (4,5 Å, минимальная частота 0) и статическая RIN. Автоматический Rg требует однозначного полного состава белковой молекулы, исходных масс и пригодных координат. Автоматических RMSD, RMSF и SASA нет. |
| `custom` | `nonperiodic`, `prepared` | Включите хотя бы один метод. Зависимости добавляются по необходимости. Подходит для явного сетевого или структурного запроса. Отсутствие обязательного входа или некорректная явная выборка могут привести к ошибке. |
| `full` | `nonperiodic`, `prepared` | Контакты и статическая RIN, сообщества, типы взаимодействий, временная RIN, отпечатки, PCA и кластеризация. Rg, RMSF по Cα и изолированная SASA белка выполняются при соблюдении условий каждого метода. Нехватка наблюдений, признаков, геометрии совмещения, элементов или дополнительных источников может дать объяснённый пропуск. |
| `exploratory` | Все три | По умолчанию те же контакты и статическая RIN. Автоматического Rg нет. Для RMSD, RMSF, SASA и явного Rg нужны запрос и соответствующие входы. Даже на подготовленных или непериодических координатах сохраняются ограничения Exploratory. |

Сначала разворачивается набор режима. Общие `methods` заменяют только переданные поля, затем `systems[].method_overrides` переопределяет поля для конкретного входа. Отключение нужной зависимости — ошибка. Full рассматривает обогащение областей при наличии аннотаций, эталона и отображения. Для физических окон требуются запрос по физическому времени, окна и `variant_id`, для контактов с липидами и гликанами — также сведения о партнёрах. Сравнения и объединение реплик требуют совместимых заданных групп и подтверждающих данных. Контроль качества (QC), повторная обработка сохранённых наблюдений и результаты профиля требуют явных источников и настроек. Full не выбирает эталон RMSD и не рассчитывает вторичную структуру.

**Выберите один вариант для пробного расчёта.** Начните в `analysis-01/` после создания `pilot.yaml` и [сохранения проверки результата](#ru-pilot). Если нужны эти методы, запускать стандартный пилот не требуется. Для `prepared` сначала выполните [внешнюю подготовку и настройку привязки](#ru-prepared). Для `nonperiodic` нужны действительно непериодические входы и ваше фактическое описание их источника и протокола. Каждый вариант получает отдельные YAML и каталоги результатов. В этом примере для одной системы оставьте `method_overrides` незаданным.

| Вариант | Измерение и требуемые сведения |
| --- | --- |
| `basic` или `full` | Выполняется соответствующий набор. Проверьте статус каждого метода. Для строгого Rg текущий контроллер устанавливает пригодность только у действительно непериодических координат с отсутствующей или нулевой ячейкой. На подготовленных входах автоматический Rg может быть пропущен даже с действительной привязкой. Явный строгий Rg на таком входе завершается ошибкой. |
| `network` | Custom с сообществами, типами взаимодействий и временной RIN, окно и шаг по 5 выбранных кадров, минимальная частота 0,25. Зависимости вычисляют контакты и статическую RIN. Сверьте состав белка и пригодность таких окон для своей задачи. |
| `structure` | Custom с RMSD, RMSF, изолированной SASA и явным `rg.selection: protein`. Нужны пригодные непериодические координаты, исходные конечные положительные массы выбранного белка. Привязка подготовленных координат сама по себе не допускает строгий Rg. |
| `fit-surface` | Отдельный Custom с RMSD, RMSF и изолированной SASA, в том числе для пригодных подготовленных координат. Выбирайте, если нужны именно эти измерения. |

В обоих структурных вариантах совпадающие атомы Cα белка совмещаются с **первым выбранным кадром**. Требуются хотя бы три конечные неколлинеарные точки. RMSD оценивает все выбранные атомы белка (Å, ≥1 кадра), RMSF — каждый выбранный Cα (Å, ≥2 наблюдаемых кадров, включая первый эталонный). Проверьте наличие одного углеродного Cα на нужный остаток, точное соответствие и порядок атомов, выбор эталона. Внешний эталон требует координат и соответствующей упорядоченной карты атомов. SASA рассчитывает поверхность изолированного белка по тяжёлым атомам (Å², ≥1 наблюдаемого кадра, радиус пробы 1,4 Å, 3840 точек, шаг 1). Нужны заданные источником элементы с поддерживаемыми радиусами (`H`, `C`, `N`, `O`, `P`, `S`, `Na`, `Cl`) и конечные несовпадающие центры. По умолчанию водород исключён. Для `with_environment` дополнительно задайте непересекающуюся `environment_selection`, объясните её в `environment_rationale` и подтвердите взаимное расположение групп. Меняйте выборки, эталон, экранирующее окружение и шаг в соответствии с протоколом. Rg измеряется в Å. Перед запуском прочитайте выведенный YAML.

Из `analysis-01/` один раз выполните блок для выбранных PBC и варианта. Он сохранит и покажет полный пробный запрос, например `prepared-basic-pilot.yaml` с корнем `results-prepared-basic-pilot` или `nonperiodic-structure-pilot.yaml`. Режим и параметры измерений заданы в генераторе.

```bash
{
read -r -p 'nonperiodic / prepared: ' policy
read -r -p 'basic / network / structure / fit-surface / full: ' recipe
[[ "$policy" = prepared || "$policy" = nonperiodic ]]
declaration=''
if [[ "$policy" = nonperiodic ]]; then
    read -r -p 'Nonperiodic source/protocol / Непериодический источник и протокол: ' declaration
    [[ "$declaration" =~ [^[:space:]] ]]
else
    sha256sum -c prepared/checked.sha256
    sha256sum -c prepared/record.sha256
fi
python -I -B - "$policy" "$recipe" "$declaration" <<'PY'
import sys
from pathlib import Path
import yaml
policy, recipe, declaration = sys.argv[1:]
assert recipe in ("basic", "network", "structure", "fit-surface", "full")
assert recipe != "structure" or policy == "nonperiodic", "Strict prepared Rg unavailable"
cfg = yaml.safe_load(Path("pilot.yaml").read_text())
s, = cfg["systems"]
assert s["frames"] == {"start": 0, "max_frames": 5} and not s.get("method_overrides")
stem = f"{policy}-{recipe}"
if policy == "prepared":
    s["trajectories"] = ["prepared/whole.trr"]
    s["pbc"] = dict(mode=policy, declaration="Intramolecular target documented in prepared/record.txt",
                    preparation_evidence_path="prepared/record.txt")
    s["input_binding_path"] = f"{stem}-pilot.binding.json"
else:
    s["pbc"] = dict(mode=policy, declaration=declaration)
cfg["mode"] = recipe if recipe in ("basic", "full") else "custom"
methods = {}
if recipe == "network":
    methods = dict(communities={}, typed_interactions={},
                   temporal_rin=dict(window_size=5, step_size=5, min_frequency=0.25))
if recipe in ("structure", "fit-surface"):
    ca = "protein and name CA"
    methods = dict(rmsd=dict(fit_selection=ca, evaluation_selection="protein",
                             reference=dict(kind="first_selected")),
                   rmsf=dict(fit_selection=ca, atom_selection=ca, reference=dict(kind="first_selected")),
                   sasa=dict(target_selection="protein", variants=["isolated"], frame_stride=1))
    if recipe == "structure":
        methods["rg"] = dict(selection="protein")
cfg["methods"] = methods
cfg["output"] = dict(root=f"results-{stem}-pilot", overwrite=False)
with open(f"{stem}-pilot.yaml", "x") as f:
    yaml.safe_dump(cfg, f, sort_keys=False)
print(Path(f"{stem}-pilot.yaml").read_text())
PY
stem="$policy-$recipe"
}
```

В той же папке и том же сеансе с установленным предыдущим блоком `stem` выполните команды ниже. Для подготовленных входов сначала создаётся и проверяется пробная привязка. Ожидайте проверенный результат по пяти кадрам (меньше только для короткой траектории). До продолжения проверьте статусы нужных методов, группы, счётчики и причины пропусков.

```bash
cfg="$stem-pilot.yaml"
if [[ "$stem" = prepared-* ]]; then
    sha256sum -c prepared/record.sha256
    python -I -B bind.py "$cfg"
fi
mania run --config "$cfg" --dry-run
mania run --config "$cfg"
mania artifacts validate --root "results-$stem-pilot"
python -I -B review.py "$cfg"
```

<a id="ru-options-all"></a>
#### Выполнить именованный запрос по всем кадрам

После проверки пилота, находясь в `analysis-01/`, введите выведенное имя без `-pilot.yaml`, например `prepared-basic`. Для нового терминала сначала выполните [блок активации](#ru-all). Команды сохранят методы, уберут ограничение кадров, изменят каталог результата и при необходимости привяжут **новый** отбор. Затем будут выполнены планирование, расчёт, валидация и проверка полного результата.

```bash
{
read -r -p 'Pilot name / Имя пилота (e.g. prepared-basic): ' stem
[[ "$stem" =~ ^(nonperiodic|prepared)-(basic|network|structure|fit-surface|full)$ ]]
test -f "$stem-pilot.yaml"
python -I -B check_input.py all
python -I -B - "$stem" <<'PY'
from pathlib import Path
import sys, yaml
stem = sys.argv[1]
cfg = yaml.safe_load(Path(f"{stem}-pilot.yaml").read_text())
s, = cfg["systems"]
assert s.pop("frames") == {"start": 0, "max_frames": 5}
assert cfg["output"] == {"root": f"results-{stem}-pilot", "overwrite": False}
cfg["output"]["root"] = f"results-{stem}-all"
if s["pbc"]["mode"] == "prepared":
    s["input_binding_path"] = f"{stem}-all.binding.json"
with open(f"{stem}-all.yaml", "x") as f:
    yaml.safe_dump(cfg, f, sort_keys=False)
PY
cfg="$stem-all.yaml"
if [[ "$stem" = prepared-* ]]; then
    sha256sum -c prepared/checked.sha256
    sha256sum -c prepared/record.sha256
    python -I -B bind.py "$cfg"
fi
cat "$cfg"
mania run --config "$cfg" --dry-run
mania run --config "$cfg"
mania artifacts validate --root "results-$stem-all"
python -I -B review.py "$cfg"
}
```

<a id="ru-prepared"></a>
### Подготовить периодическую траекторию для внутримолекулярных измерений

**Область применения примера.** Одна подтверждённая связная белковая молекула, внутримолекулярные контакты или внутренние измерения после совмещения либо изолированная поверхность, все атомы в исходном порядке TPR, один исходный XTC или TRR с координатами и действительная периодическая ячейка на каждом кадре. Измерение требует целой молекулы внутри каждого кадра. Непрерывная диффузия, конкретная ориентация и расположение второй молекулы для этой задачи не требуются. Если важны сборка комплекса, межмолекулярные расстояния, SASA с окружением или состав группы неясен, сначала установите и проверьте протокол для этих групп. До получения свидетельств остановите строгий анализ.

После проверки входа из `analysis-01/` с совместимым GROMACS (`gmx`, проверено на 2023.3) и активным окружением выполните блок **один раз** для описанного случая. `trjconv -pbc whole` собирает разорванные связные молекулы. Выходная группа — **System** (все атомы в существующем порядке), без отбора по времени, совмещения, центрирования и прореживания. Создаётся отдельная координатная траектория `prepared/whole.trr`. Сохраняются исходные копии и TPR. Проверка сравнивает все кадры, последовательность времён, ячейки, положения соответствующих атомов с учётом трансляций ячейки и длины связей (минимальный образ в исходнике, прямое расстояние после подготовки). Максимумы выведены в Å. [Руководство GROMACS по trjconv](https://manual.gromacs.org/2023.3/onlinehelp/gmx-trjconv.html)

<details><summary>Выполнить внешнюю обработку и проверить каждый кадр</summary>

```bash
raw=$(cat raw-path.txt)
mkdir prepared
sha256sum input/topol.tpr "$raw" > prepared/original.sha256
gmx --version > prepared/gmx-version.txt
printf 'System\n' | gmx trjconv -s input/topol.tpr -f "$raw" \
    -o prepared/whole.trr -pbc whole -novel -noforce 2>&1 | tee prepared/trjconv.log
gmx check -f prepared/whole.trr 2>&1 | tee prepared/check.log
sha256sum -c prepared/original.sha256
python -I -B - "$raw" <<'PY' | tee prepared/geometry.txt
import sys
import MDAnalysis as mda
import numpy as np
from MDAnalysis.lib.distances import calc_bonds

u, v = (mda.Universe("input/topol.tpr", p) for p in (sys.argv[1], "prepared/whole.trr"))
protein = u.select_atoms("protein")
assert len(protein) and len(protein.fragments) == 1
assert set(protein.indices) == set(protein.fragments[0].indices)
assert len(u.atoms) == len(v.atoms) and len(u.trajectory) == len(v.trajectory) > 0
a, b = protein.bonds.indices.T
assert len(a)
worst = np.zeros(4)
for raw, whole in zip(u.trajectory, v.trajectory, strict=True):
    assert raw.frame == whole.frame and raw.time == whole.time
    box = raw.dimensions
    assert box is not None and np.isfinite(box).all() and (box[:3] > 0).all()
    assert np.array_equal(box, whole.dimensions)
    x, y = raw.positions, whole.positions
    assert np.isfinite(x).all() and np.isfinite(y).all()
    direct = calc_bonds(y[a], y[b])
    periodic = calc_bonds(x[a], x[b], box=box)
    worst = np.maximum(worst, [calc_bonds(x, y, box=box).max(),
                               abs(direct - periodic).max(),
                               calc_bonds(x[a], x[b]).max(), direct.max()])
print("frames, system atoms, protein atoms, protein bonds:",
      len(u.trajectory), len(u.atoms), len(protein), len(a))
print("max A: same-slot displacement modulo cell, bond-length difference,"
      " raw direct bond, prepared direct bond:", *worst)
PY
sha256sum -c prepared/original.sha256
sha256sum input/topol.tpr "$raw" prepared/whole.trr prepared/{gmx-version.txt,trjconv.log,check.log,geometry.txt} > prepared/checked.sha256
```

</details>

Прочитайте группу, версию программы и команду в `prepared/trjconv.log` и `prepared/gmx-version.txt`. Изучите `prepared/check.log` и `prepared/geometry.txt`. Сопоставьте невязки положений и разности длин связей с точностью исходного формата и ожидаемыми связями молекулы. Просмотрите кадры, в которых исходная молекула пересекала границу, проверьте геометрию после подготовки. Обоснуйте взаимное расположение всех групп измерения. Целостность одного белка не определяет положение другой цепи или экранирующей группы. Если порядок, время, целостность молекулы или размещение остаются неясными, остановитесь. Контрольные суммы связывают файлы с их содержимым и не устанавливают эти научные факты.

Из `analysis-01/` **только после этих проверок** введите фактическое основание для порядка атомов, соответствия кадров, состава группы, целостности, размещения и границ применимости. Введите `CONFIRM`, только если оба порядка проверены. В `prepared/record.txt` сохранятся программа, команда, группа, суммы файлов, результаты измерений и ваша оценка. Личность рецензента или решение о публикации не подставляются.

```bash
{
sha256sum -c prepared/checked.sha256
read -r -p 'Atom/frame source and order / Источник и порядок атомов и кадров: ' lineage
read -r -p 'Target, integrity, placement, limits / Группа, целостность, размещение, ограничения: ' assessment
read -r -p 'Both orders verified / Оба порядка подтверждены (CONFIRM): ' answer
[[ "$answer" = CONFIRM && "$lineage" =~ [^[:space:]] && "$assessment" =~ [^[:space:]] ]]
{
    printf 'gmx trjconv -s input/topol.tpr -f %s -o prepared/whole.trr -pbc whole -novel -noforce\nGroup: System\n' "$(cat raw-path.txt)"
    cat prepared/gmx-version.txt prepared/checked.sha256 prepared/geometry.txt
    printf 'Source/order: %s\nTarget/integrity/placement/limits: %s\nAtom and frame order confirmed by operator.\n' "$lineage" "$assessment"
} > prepared/record.txt
sha256sum prepared/record.txt > prepared/record.sha256
}
```

В той же папке сохраните блок для привязки одного файла без изменений. У MANIA есть строгий модуль чтения привязок, но для обычного входа GROMACS нет команды CLI для их записи. Пример использует установленные схему и модуль чтения, сверяет проверенные суммы и создаёт рядом с YAML новый JSON `mania.input_binding.v1`. Каждой уникальной роли соответствуют переносимый относительный путь, размер в байтах и SHA-256. Включены топология и обязательные роли `raw_trajectory`, `prepared_trajectory`, `preparation_evidence`. Идентичность включает проект, систему, траекторию, реплику, движок и дополнительные метки. Записываются протокол, суммы исходного и подготовленного файлов и свидетельства, а также подтверждённое сохранение порядка атомов и кадров. Текст протокола составляет оператор. Проверка файла не устанавливает верность написанного.

<details><summary>Сохранить программу записи привязки к выбранным кадрам</summary>

```bash
cat > bind.py <<'PY'
import hashlib, json, sys
from pathlib import Path
import yaml
from mania.input_binding import InputBinding, read_input_binding
from mania.run_config import RunConfig

cfg = RunConfig.model_validate(yaml.safe_load(Path(sys.argv[1]).read_text()))
s, = cfg.systems
assert s.engine == "gromacs" and s.pbc.mode == "prepared" and s.physical_time is None
prepared, = s.trajectories
roles = {"topology": s.topology, "raw_trajectory": Path(Path("raw-path.txt").read_text().strip()),
         "prepared_trajectory": prepared, "preparation_evidence": s.pbc.preparation_evidence_path}
files, digests = [], {}
for role, path in roles.items():
    with path.open("rb") as f:
        digests[role] = hashlib.file_digest(f, "sha256").hexdigest()
    files.append(dict(role=role, path=path.as_posix(), size_bytes=path.stat().st_size,
                      sha256=digests[role]))
record = roles["preparation_evidence"].read_text()
assert record.endswith("Atom and frame order confirmed by operator.\n")
for role in ("topology", "raw_trajectory", "prepared_trajectory"):
    assert f"{digests[role]}  {roles[role].as_posix()}" in record.splitlines()
body = dict(schema_version="mania.input_binding.v1", kind="mania_input_binding",
            identity=s.identity(cfg.project).to_dict(), files=files, reference=None,
            mapping_sha256=None, temporal_request=s.frames.model_dump(mode="json"),
            preparation=dict(mode="prepared", protocol=record.splitlines()[0],
                atom_order_preserved=True, frame_order_preserved=True,
                raw_sha256=digests["raw_trajectory"], prepared_sha256=digests["prepared_trajectory"],
                evidence_sha256=digests["preparation_evidence"], reviewer=None, note=None))
binding = InputBinding.model_validate_json(json.dumps(body))
dest = s.input_binding_path
assert dest.parent == Path(".")
binding.verify(dest.parent)
with dest.open("x") as f:
    f.write(binding.model_dump_json(indent=2) + "\n")
print(dest, read_input_binding(dest, root=dest.parent).temporal_request)
PY
```

</details>

Вернитесь к [выбору методов](#ru-methods), укажите `prepared` и нужный вариант. YAML выбирает `prepared/whole.trr`, `pbc.preparation_evidence_path: prepared/record.txt` и соседнее поле `input_binding_path`. Для пилота полный отбор — `start: 0, stop: null, stride: 1, max_frames: 5, indexes: null`. Для всех кадров `max_frames` становится `null`. Старая привязка будет отвергнута при построении плана. Планирование сверяет идентичность, отбор, наличие файлов и размеры. При выполнении проверяются суммы, заявления о сохранении порядка и выбранные пути. Сохраните всю папку свидетельств и обе привязки.

При нескольких подготовленных частях v1 проверяет, что единственный привязанный подготовленный путь входит в список выбранных траекторий. Происхождение остальных частей остаётся непроверенным. Для непрерывного измерения подайте одну пару исходного и подготовленного файлов с внешне проверенными картами соответствия исходным частям и кадрам в их порядке. Если соответствие установить нельзя, остановитесь. Отдельные расчёты по частям дают результаты только по этим частям.

<a id="ru-repeat"></a>
### Проанализировать вторую траекторию

Для второй независимой реплики той же системы и того же протокола с **неподтверждёнными** координатами вернитесь к папке установки с активным окружением. Пример создаёт соседнюю рабочую папку и переносит лишь две проверки.

```bash
cd "$MANIA_SESSION"
mkdir analysis-02
cd analysis-02
cp ../analysis-01/{check_input.py,review.py} .
```

Оставайтесь в `analysis-02/`. Выполните здесь [блок копирования входов](#ru-input-copy) со **вторыми** TPR и траекторией. Для идентификаторов из примера выполните блок ниже. Он проверит новые входы и создаст пилот с `trajectory-02`, `replica-02` и выбранным форматом. Если вы меняли идентификаторы первого YAML, используйте другой путь в `analysis-02/`: выполните `python -I -B check_input.py pilot`, [создайте новый пробный YAML](#ru-write-pilot) и укажите фактические проект, систему и новые идентификаторы траектории и реплики. В этом случае пропустите блок для идентификаторов из примера. Другой системе нужен свой `id`. Для подготовленной реплики нужны собственные свидетельства и привязки.

```bash
python -I -B check_input.py pilot
python -I -B - <<'PY'
from pathlib import Path
import yaml
text = Path("../analysis-01/pilot.yaml").read_text()
s, = yaml.safe_load(text)["systems"]
assert s["pbc"]["mode"] == "unverified" and "input_binding_path" not in s
assert (s["trajectory_id"], s["replica_id"]) == ("trajectory-01", "replica-01")
old = s["trajectories"][0]
for original, new in (("trajectory_id: trajectory-01", "trajectory_id: trajectory-02"),
                      ("replica_id: replica-01", "replica_id: replica-02"),
                      (f"trajectories: [{old}]", "trajectories: [" +
                       Path("raw-path.txt").read_text().strip() + "]")):
    assert text.count(original) == 1
    text = text.replace(original, new)
with open("pilot.yaml", "x") as f:
    f.write(text)
PY
cat pilot.yaml
```

Из `analysis-02/` выполните [четыре команды пилота](#ru-run-pilot), проверьте результат, затем здесь же выполните [блок всех кадров](#ru-all). Оба результата окажутся во второй рабочей папке. В новом терминале в последней команде `cd` блока активации укажите `analysis-02`. Храните результаты двух реплик раздельно.

<a id="ru-help"></a>
### Устранить ошибку проверки

| Признак или этап | Действие |
| --- | --- |
| Нет MDAnalysis или запущена другая сборка | Активируйте проверенное окружение. Установите `".[md]"` из нужной ревизии в новое venv, повторите проверки pip, импорта и файлов ядра. |
| TPR не читается, число атомов расходится или порядок неизвестен | Проверьте версии записи и чтения TPR, порядок исходного экспорта и соответствие топологии. Остановитесь до подтверждения. |
| В TRR отсутствуют координаты запрошенного кадра | Получите запись координат для той же совокупности кадров. Скорости и силы не заменяют положения. |
| Ошибка YAML или CLI (обычно код 2) | Проверьте отступы, схему, буквальные пути, ключи, зависимости методов, имя файла и папку. |
| Заявлены непериодические координаты, обнаружена ненулевая ячейка | Сверьте исходные координаты и протокол. Сохраните ячейку. При наличии оснований используйте подготовленный вход или явный неподтверждённый Exploratory для подходящей задачи. |
| Нет привязки, не совпали отбор, идентичность, размер, а при расчёте — сумма или путь | Сверьте YAML с исходной и подготовленной траекториями и свидетельством. Восстановите оригинальные байты или повторите подготовку и оценку. Создайте новую привязку к фактическому отбору. |
| Пустая или неоднозначная группа, невалидные совмещение или эталон, отсутствуют массы или элементы | Проверьте выбранные атомы, порядок, источник масс и элементов, геометрию и карту соответствия. Выберите метод, для которого есть основания. |
| Каталог результата существует | Используйте новую рабочую папку или новый корень результата. Сохраните прежний результат. Автоматического продолжения нет. |
| Расчёт или валидация завершились ошибкой | Проверьте код выхода, `run.log`, сводку, происхождение и реестр файлов. Код 3 обычно связан со входом или предварительной проверкой, 4 — с расчётом либо валидацией, 5 — с ожиданием решения по QC, 130 — с прерыванием. Изучите сохранённый частичный результат. После исправления выполните новый запуск в другой каталог. |
| `completed_with_skips` | Прочитайте статус и причину у каждого метода. Если нужный метод не завершился, остановитесь и обеспечьте его предпосылки. Целостность, индикатор прогресса и код 0 не устанавливают научную пригодность. |

<a id="ru-smoke"></a>
### Необязательная проверка и другие рабочие процессы

Из папки установки или любой из двух рабочих папок с заданным `MANIA_SESSION` и активным окружением выполните один раз без изменений. В новую `smoke/` копируются только комплектные синтетический двухкадровый файл формата Protein Data Bank (PDB) из четырёх атомов и YAML для Basic. Ожидаются завершённые контакты и статическая RIN и успешная валидация. Синтетический PDB проверяет работу общего загрузчика, в этом примере Rg отключён.

```bash
(
    cd "$MANIA_SESSION"
    mkdir smoke
    cp MANIA/examples/{basic.yaml,tiny.pdb} smoke/
    cd smoke
    mania run --config basic.yaml --dry-run
    mania run --config basic.yaml
    mania artifacts validate --root results-basic
)
```

Ядро работает независимо от необязательного профиля NaPi2b, проекта FAIR и внешнего приложения визуализации WANIA. Локальная команда `mania run` не отправляет задание Slurm. Для научной квалификации реального входа и публикации требуются отдельные доказательства и рассмотрение. [Русское руководство](docs/rus/README.md) · [Установка](docs/rus/quickstart.md#install) · [Команды и планировщик](docs/rus/commands.md) · [Квалификация](docs/rus/outputs.md#qualification) · [Поиск результата после прерывания](docs/rus/outputs.md#publication)

**Для NAMD предусмотрен отдельный процесс.** Для полноатомных входов NAMD 3.0.3 применяйте `mania prepare-native` к каждому входу и проверяйте соответствия исходных имён локальным файлам в `readiness.json`. Подтверждённое время может сохраняться, когда отсутствие начального PDB блокирует проверку порядка атомов и построение плана. Для экспортированных PSF/DCD проверьте подготовленный совместимый PSF, соответствие атомов и кадров, химические данные загруженной топологии. В примерах по кадрам файла и проверенным сегментам используется один расчётный DCD на вход. [Нативная подготовка](docs/rus/namd-inspection.md#native-preparation) · [Проверка экспорта](docs/rus/namd-inspection.md#synthetic) · [Кадры файла](docs/rus/namd-inspection.md#frame-only) · [Проверенные сегменты](docs/rus/namd-inspection.md#verified-segments)

При утрате родительской траектории NAMD команда `mania diagnose-export` проверяет гипотезы о порядке атомов, который остаётся неподтверждённым. Условный расчёт по кадрам файла требует обзора v2 и `reconstruct acknowledge --review FILE`. Для подготовленных внешней программой сегментов действуют свои требования к свидетельствам. Сохранённый Python API кластеризации записывает `conformation_labels_{condition}.csv` методом детерминированных k-средних по контактным отпечаткам или координатам PCA. Эквивалентность цепочке PCA и k-средних в ноутбуке не проверена. [Диагностика экспорта](docs/rus/diagnose-export.md) · [Реконструкция](docs/rus/reconstruction.md) · [Шаг SASA](docs/rus/configuration.md#sasa-frame-stride) · [Кластеризация](docs/rus/science.md#clustering)

---

<a id="en-start"></a>
## English

[Install](#en-install) → [Check your inputs and pilot](#en-check) → [Run all frames](#en-all) → [Read results](#en-results) · [Prepared coordinates](#en-prepared) · [Choose methods](#en-methods) · [Second trajectory](#en-repeat) · [Troubleshooting](#en-help) · [Русский](#ru-start)

<a id="en-install"></a>
### Install and identify MANIA

For an existing GROMACS run, start with its run-input file (TPR, used as the topology) and one trajectory with coordinates, either compressed XTC or coordinate-bearing TRR. Open Bash in a **fresh writable parent directory** on Linux or WSL (Windows Subsystem for Linux). You need Git, GNU coreutils and sed, Python 3.12 with `venv` and pip, access to GitHub and the Python package index, and space for the environment, inputs and results. The package metadata requires Python ≥3.11. This route uses 3.12 and compatible binary wheels. The base install uses NumPy, Pydantic and PyYAML. The `md` extra adds the coordinate reader. MDAnalysis reads GROMACS files directly. The `gmx` executable is needed only for the optional external preparation below.

**Pasting commands.** Paste one complete block at a time, including the outer braces when present. Wait for the terminal prompt before entering each answer. The braces keep Bash from reading subsequent commands as answers during a multiline paste. To keep your original terminal open if a check fails, first start a separate shell with `bash -i` and continue in that shell.

At the prompt press **Enter** for current `main`. To reproduce an earlier checkout, start in another fresh parent and enter the full Git commit identifier (SHA) from its `source-revision.txt`. Run the entire block. It creates sibling `MANIA/` (source) and `venv/`, records the checked-out revision and installs a regular wheel. Expect `No broken requirements found.`, the environment’s `mania` command, `mania 0.2.0`, an import under `venv/` and MDAnalysis `2.10.0` with the TPR/XTC/TRR readers. Any failed check stops the shell.

```bash
{
set -euo pipefail
set -C
export MANIA_SESSION="$(pwd -P)"
unset PYTHONPATH PYTHONHOME
export PYTHONNOUSERSITE=1
test ! -e MANIA
test ! -e venv
git clone --branch main https://github.com/2Myaka2/MANIA.git MANIA
read -r -p 'SHA (Enter = main): ' revision
if [[ -n "$revision" ]]; then
    [[ "$revision" =~ ^[0-9a-f]{40}$ ]]
    git -C MANIA switch --detach "$revision"
    test "$(git -C MANIA rev-parse HEAD)" = "$revision"
fi
git -C MANIA rev-parse HEAD > source-revision.txt
cat source-revision.txt
python3.12 -m venv venv
source venv/bin/activate
(cd MANIA && python -m pip install ".[md]")
python -m pip check
python -m pip list --format=freeze > installed-versions.txt
command -v mania
test "$(command -v mania)" = "$VIRTUAL_ENV/bin/mania"
mania --version
python -I -B - <<'PY'
import hashlib, sys
from pathlib import Path
from importlib.metadata import version
import mania, MDAnalysis
from MDAnalysis.coordinates import XTC, TRR
from MDAnalysis.topology.TPRParser import TPRParser

def hashes(root):
    return {p.relative_to(root): hashlib.sha256(p.read_bytes()).digest()
            for p in root.rglob("*.py")}

installed = Path(mania.__file__).resolve().parent
assert installed.is_relative_to(Path(sys.prefix).resolve())
assert version("mania-wania") == mania.__version__ == "0.2.0"
assert hashes(installed) == hashes(Path("MANIA/src/mania"))
print(sys.version, installed, MDAnalysis.__version__,
      TPRParser.__name__, XTC.XTCReader.__name__, TRR.TRRReader.__name__)
PY
}
```

The distribution is `mania-wania==0.2.0`, the Python import and command-line interface (CLI) are `mania`. Multiple commits share this version. The check compares every installed Core Python source file to the checkout. Keep the SHA and `installed-versions.txt`. For numerical reproduction also retain the original dependency artifacts and hashes, Python build, platform and numerical libraries. [Reproducibility](docs/eng/reproducibility.md#environment)

<a id="en-check"></a>
### Check the inputs and plan a pilot

Keep the same Bash session. From the installation parent, create a **new** workspace. With these names you will now be in `analysis-01/`. An optional [bundled smoke test](#en-smoke) is independent of this route.

```bash
cd "$MANIA_SESSION"
mkdir analysis-01
cd analysis-01
```

<a id="en-input-copy"></a>

From this empty workspace, supply the **literal absolute paths** to your own TPR (GROMACS run input containing the topology) and one trajectory. Enter either `xtc` for compressed coordinates or `trr` for a TRR containing coordinates on every requested frame. Paste paths without quotes at the prompts. This copies the inputs into `input/` and records your format choice in `raw-path.txt`. All subsequent blocks work for either choice.

```bash
{
mkdir input
read -r -e -p 'TPR: ' tpr_file
read -r -p 'xtc / trr: ' fmt
[[ "$fmt" = xtc || "$fmt" = trr ]]
read -r -e -p 'XTC / TRR: ' traj_file
[[ "$tpr_file" = /*.tpr && "$traj_file" = /*."$fmt" ]]
cp --reflink=auto -- "$tpr_file" input/topol.tpr
cp --reflink=auto -- "$traj_file" "input/trajectory.$fmt"
printf '%s\n' "input/trajectory.$fmt" > raw-path.txt
}
```

Check the source that wrote or exported the trajectory. The TPR must describe the **same atoms in the same order** as every coordinate array. If solvent or ions were stripped, obtain the matching topology and the exact ordered export selection. Equal counts cannot detect a permutation. If the order or topology version cannot be established, stop. For a single uninterrupted run split into files, list consecutive, nonoverlapping parts in source order, e.g. `trajectories: [input/part01.xtc, input/part02.xtc]`. Verify atom order, times and restart boundaries for each part against the write records. Resolve duplicates, gaps or changed order before interpreting a continuous series. An XTC and a TRR of the same interval are alternatives. Give independent trajectories/replicas distinct entries or workspaces. The copyable checks below cover **one input, one file**.

From `analysis-01/`, with the environment active and copies in place, run this unchanged. It saves a local input check and reads up to five frames. Compare the reader’s lengths, times, box, protein group and representative atom identities with your protocol. Resolve missing coordinates, unreadable frames or an unexpected group before planning. The full check later streams every frame.

```bash
cat > check_input.py <<'PY'
import sys
from pathlib import Path
import MDAnalysis as mda
import numpy as np

raw = Path("raw-path.txt").read_text().strip()
u = mda.Universe("input/topol.tpr", raw)
protein = u.select_atoms("protein")
assert len(protein) and u.trajectory.n_atoms == len(u.atoms)
n = len(u.trajectory)
assert n > 0 and sys.argv[1] in ("pilot", "all")
limit = min(5, n) if sys.argv[1] == "pilot" else n
print("source frames, atoms, protein atoms/residues:", n, len(u.atoms),
      len(protein), len(protein.residues))
print("protein segments:", protein.segments.segids.tolist())
print("first protein atoms (index, segid, resid, resname, name):",
      [(a.index, a.segid, a.resid, a.resname, a.name) for a in protein[:8]])
for i in range(limit):
    ts = u.trajectory[i]
    if not ts.has_positions or not np.isfinite(ts.positions).all():
        raise ValueError(f"Missing/nonfinite coordinates at source frame {i}")
    if i == 0 or i == limit - 1:
        print("frame, time_ps, cell:", i, ts.time, ts.dimensions)
print("coordinate frames checked:", limit)
PY
python -I -B check_input.py pilot
```

**Choose in this order.** First establish what the coordinates and periodic boundary conditions (PBC) represent. Then choose the methods that answer your question. Finally choose the source-frame range. Processing every frame and selecting the `full` preset are independent decisions.

| What you can establish | Configuration for these coordinates | Decision |
| --- | --- | --- |
| The source is genuinely nonperiodic | `pbc.mode: nonperiodic`, meaningful `declaration`, no preparation path | Any nonzero cell length on a checked frame contradicts the declaration, including in Exploratory. A missing box alone proves no preparation history. |
| A periodic input was prepared externally for this particular measurement | `pbc.mode: prepared`, `declaration`, `pbc.preparation_evidence_path` **and sibling** `systems[].input_binding_path` | Select the actual prepared trajectory, preserve the raw source and verify the binding. Follow the [worked preparation](#en-prepared) for its stated scope. |
| Raw periodic, uncertain, or processed without adequate evidence | `mode: exploratory`, `pbc.mode: unverified`, honest `declaration`, no preparation path | Read coordinates as supplied. Basic, Custom and Full reject this declaration. Stop if your question requires established placement. |

MANIA applies no minimum-image correction, wrapping, unwrapping, centering or molecule reconstruction on this route. A protein split across a boundary can lose intramolecular contacts and distort size or fitted displacements. Two intact molecules in different periodic images can still give wrong interface distances or occlusion. Preserve the box and choose a declaration supported by the source.

<a id="en-write-pilot"></a>

**Write the pilot.** From `analysis-01/` with `raw-path.txt`, run the block to save and display a complete request in YAML, a text format that uses indentation to group settings. It shows the XTC version verbatim. Choosing TRR writes `trajectories: [input/trajectory.trr]` in exactly the same place. Both use `input/topol.tpr`. This minimal Exploratory request calculates protein heavy-atom contacts at **4.5 Å** (ångströms) and a static residue interaction network (RIN). It requests no structural measurements. Use this file as a template only if you intend a different analysis. In that case go to [Choose methods](#en-methods) before executing a pilot.

```bash
sed "s|input/trajectory.xtc|$(cat raw-path.txt)|" > pilot.yaml <<'YAML'
schema_version: mania.run_config.v1
project: study-01
mode: exploratory
systems:
  - id: system-01
    trajectory_id: trajectory-01
    replica_id: replica-01
    engine: gromacs
    topology: input/topol.tpr
    trajectories: [input/trajectory.xtc]
    frames: {start: 0, max_frames: 5}
    pbc: {mode: unverified, declaration: "Coordinate preparation for this measurement is unverified."}
methods: {}
output: {root: results-pilot, overwrite: false}
YAML
cat pilot.yaml
```

`schema_version` selects the closed `mania.run_config.v1` schema for this GROMACS route. `project` names the project, `mode` selects the preset, and each `systems` entry has a system `id`, `trajectory_id`, `replica_id`, reader `engine`, `topology` and ordered `trajectories`. Open `pilot.yaml` in a text editor, change the three IDs and project to your actual identities and save as UTF-8. Give the `pbc.declaration` that applies to your input. Keep the input bytes, identities and representation the same through the pilot and complete run. The ready-made repeat example below uses the printed example IDs. `methods: {}` keeps preset defaults. `frames` starts at zero, `stop` is exclusive, `stride` is measured in source frames, and `max_frames` caps the selected count. The pilot takes frames 0 through 4 if available.

Relative YAML paths start at the YAML’s directory, including `output.root`. Use literal filenames or absolute Linux paths. No `~`, variables, wildcards, Windows drive paths or `..` traversal. A binding’s portable relative paths start at the binding’s own directory. Keep bound files beneath it, with distinct roles, no symlinks, absolute paths or traversal. Keep source, input and each result root separate. `overwrite: false` protects an existing result.

<a id="en-pilot"></a>
#### Run and inspect the pilot

From `analysis-01/`, with the environment active, save this read-only result check once. It uses the installed reader and the original request to get the expected count independently. It prints the actual statuses, parameters, identity, observed count, output paths and a representative row of each comma-separated values (CSV) table. Controller records and graphs use JavaScript Object Notation (JSON). The count check covers the contiguous five-frame and all-frame requests on this page.

<details><summary>Save the result check in your workspace</summary>

```bash
cat > review.py <<'PY'
import csv, json, sys
from collections import Counter
from pathlib import Path
import MDAnalysis as mda
import yaml

cfg = yaml.safe_load(Path(sys.argv[1]).read_text())
s, = cfg["systems"]
root = Path(cfg["output"]["root"])
def read(name):
    return json.loads((root / name).read_text())
summary = read("summary.json")
mapping, = read("run_plan.json")["path_identity_map"]
print("run:", summary["run_id"], summary["status"], mapping)
assert [mapping] == summary["path_identity_map"]
identity = mapping["input_identity"]
assert (identity["project"], identity["system_id"], identity["trajectory_id"], identity["replica_id"]
        ) == (cfg["project"], s["id"], s["trajectory_id"], s["replica_id"])
if "scientific_qualification" in summary:
    q = summary["scientific_qualification"]
    print(q["scientific_validation_status"], "authoritative_release_eligible:",
          q["authoritative_release_eligible"], q["source_scopes"])
for m in summary["methods"]:
    if m["status"] != "not_requested":
        print(m["method_id"], m["status"], m["reason_code"], m["effective_parameters"])
assert summary["status"] in ("completed", "completed_with_skips")
u = mda.Universe(s["topology"], *s["trajectories"])
n = len(u.trajectory)
selector = s.get("frames", {})
assert selector in ({}, {"start": 0, "max_frames": 5})
expected = min(5, n) if selector else n
sample, = read("provenance/run_provenance.json")["sampling_by_condition"]
observed = sample["effective"]
print("expected, observed:", expected, observed)
assert (observed["source_frame_count"], observed["sampled_frame_count"],
        observed["first_source_frame_index"], observed["last_source_frame_index"]
        ) == (n, expected, 0, expected - 1)
selected = Counter((r.segid, str(r.resid), r.resname) for r in u.select_atoms("protein").residues)
for a in summary["artifact_references"]:
    path = root / a["path"]
    if a["role"] == "residue_table":
        with path.open(newline="") as f:
            exported = Counter((r["segment_id"], r["resid"], r["resname"]) for r in csv.DictReader(f))
        print("selected residues absent from table:", selected - exported)
        print("unexpected exported residues:", exported - selected)
    if path.suffix == ".csv":
        with path.open(newline="") as f:
            rows = csv.DictReader(f)
            first = next(rows, None)
            flags = {"rmsd_timeseries": ("state", "resolved"), "rg_timeseries": ("frame_passed", "true")}
            if first and a["role"] in flags:
                field, value = flags[a["role"]]
                count = int(first[field] == value) + sum(r[field] == value for r in rows)
                print(a["role"], "measured frames:", count, "of", expected)
        print(path, first)
    elif path.suffix == ".json" and "systems" in Path(a["path"]).parts:
        print(path)
PY
```

</details>

<a id="en-run-pilot"></a>

For the unverified pilot, stay in `analysis-01/` and run the four commands unchanged. The dry run checks the schema, request, paths, output ownership and bounded prerequisites. It writes no results and defers trajectory reading, full digests, group eligibility and measurement geometry. Execution creates `results-pilot/`. Validation checks the saved artifacts and their bindings.

```bash
mania run --config pilot.yaml --dry-run
mania run --config pilot.yaml
mania artifacts validate --root results-pilot
python -I -B review.py pilot.yaml
```

**Stop here and read the pilot.** Expect `contacts` and `static_rin` both `completed` and an observed count of `min(5, source frames)`. Check the planned/effective selections, protein segments and residue identities against the group you intended. Use the full roster and status guidance under [Read results](#en-results). Investigate a mismatch, failed method, unexpected skip, wrong group, missing frame or contradictory declaration before continuing. Exploratory records `SCIENTIFIC_VALIDATION_NOT_PERFORMED`, `authoritative_release_eligible=false` and, for this request, `PBC_UNVERIFIED`. Technical success leaves that qualification in force.

<a id="en-all"></a>
### Run all source frames

In the same terminal stay in `analysis-01/`. **New terminal only:** open Bash in the original installation parent (the directory containing `source-revision.txt`), then run this block unchanged. It reactivates the recorded installation and enters the first analysis workspace.

```bash
set -euo pipefail
set -C
export MANIA_SESSION="$(pwd -P)"
unset PYTHONPATH PYTHONHOME
export PYTHONNOUSERSITE=1
source venv/bin/activate
test "$(git -C MANIA rev-parse HEAD)" = "$(cat source-revision.txt)"
test "$(command -v mania)" = "$VIRTUAL_ENV/bin/mania"
mania --version
cd analysis-01
```

After accepting the pilot, run this block from `analysis-01/`. It checks every source frame for coordinates, removes exactly the displayed five-frame selector, changes only the result root, and verifies the two YAML objects agree on everything else. Keep the pilot selector and output line in their displayed form for this exact edit. It displays, plans, executes and validates `all.yaml` in fresh `results-all/`. For a prepared or named method request use its [selector-bound complete step](#en-options-all) instead.

```bash
python -I -B check_input.py all
python -I -B - <<'PY'
from pathlib import Path
import yaml
text = Path("pilot.yaml").read_text()
selector = "    frames: {start: 0, max_frames: 5}\n"
root = "output: {root: results-pilot, overwrite: false}"
assert text.count(selector) == text.count(root) == 1
complete = text.replace(selector, "").replace(root, root.replace("pilot", "all"))
before, after = map(yaml.safe_load, (text, complete))
assert before["systems"][0].pop("frames") == {"start": 0, "max_frames": 5}
before["output"]["root"] = "results-all"
assert before == after
with open("all.yaml", "x") as f:
    f.write(complete)
PY
cat all.yaml
mania run --config all.yaml --dry-run
mania run --config all.yaml
mania artifacts validate --root results-all
python -I -B review.py all.yaml
```

<details><summary>Complete all-frame YAML for the standard XTC request</summary>

```yaml
schema_version: mania.run_config.v1
project: study-01
mode: exploratory
systems:
  - id: system-01
    trajectory_id: trajectory-01
    replica_id: replica-01
    engine: gromacs
    topology: input/topol.tpr
    trajectories: [input/trajectory.xtc]
    pbc: {mode: unverified, declaration: "Coordinate preparation for this measurement is unverified."}
methods: {}
output: {root: results-all, overwrite: false}
```

For the TRR choice the full trajectory line is `trajectories: [input/trajectory.trr]`. The generated and printed requests retain any identities and declaration you supplied. Omitted `frames` means start 0, stride 1, no stop, index list or count cap. Check method settings too, especially `sasa.frame_stride` and per-system overrides. SASA with stride `s` takes positions 0, s, 2s, … in the selected roster. Other methods keep their own populations. Temporal RIN groups the sorted unique frame indexes present in accepted contact rows, so its windows can cover fewer frames than the trajectory reader counted.

</details>

<a id="en-results"></a>
### Read results and verify coverage

Open `summary.json` **inside the root just validated**. Read its overall status and every intended method’s `status`, `reason_code` and `effective_parameters`. `completed_with_skips` requires an explanation for each skipped preset. `not_requested` carries no measurement. A failed, cancelled or pending-review result can contain readable files. Integrity validation alone can succeed on a recorded failure. Structural measurements include root-mean-square deviation (RMSD), root-mean-square fluctuation (RMSF), solvent-accessible surface area (SASA) and radius of gyration (Rg).

| Where to look, relative to the result root | What to check |
| --- | --- |
| `run_plan.json` → `path_identity_map`, also in `summary.json` | Match project/system/trajectory/replica to `system_token` and `trajectory_token`. This single-input example uses `systems/s0001/t0001/`. `artifact_references` in the summary lists actual role/path pairs. |
| `provenance/run_provenance.json` → `sampling_by_condition[].effective` | Compare `source_frame_count`, `sampled_frame_count`, first/last source indexes and times (ps) with the independent reader count and original write schedule. Expect `N` and indexes `0…N−1` for the complete run. Inspect `effective_config.yaml` and method-specific counts too. |
| `systems/s0001/t0001/preprocessing/` | `residue_table.csv` lists source residues. Compare `segment_id`, `resid` and `resname` across the roster with the intended group. In `contact_edges.csv`, `contact_frame_count / total_frame_count` gives `contact_frequency` over included frames. `minimum_distance` and `mean_minimum_distance` use `distance_unit`. With typed exports, `protein_contact_edges.csv` gives `edge_type`, `sampled_frame_count`, `contact_freq` and `mean_dist_A`. |
| `systems/s0001/t0001/analysis/` | `graph.json` contains nodes, edges, interaction types and weights. `centrality_t0001.csv` gives per-node metrics. Communities and temporal RIN add their own tables. A positive-edge table can be empty. Edge rows are never a frame counter. |
| Structural artifacts under `preprocessing/` when completed | `rmsd_timeseries.csv` gives `state` and `rmsd_A` per sample. Count rows with `state: resolved`. `rmsf_atoms.csv` has `rmsf_A` and `observed_frame_count` per atom. `sasa_total_means.csv` gives `mean_sasa_A2` and its observed count per variant. `rg_timeseries.csv` gives `rg_value`, `rg_unit` and `frame_passed`. Check actual fit/evaluation/target rosters in the measurement JSONs and Rg selection/count in its effective parameters. |

For a compact check of the **standard** complete analysis, run this unchanged from `analysis-01/` after validation. It prints the actual graph size and first contact. The pilot and complete checks compare exported residue identities with the reader’s protein selection. Investigate differences against your protocol, including isolated residues without a representative alpha carbon (Cα). An absent row, blank field or failed frame cannot be counted as a measured zero.

```bash
python -I -B - <<'PY'
import csv, json
from pathlib import Path
root = Path("results-all")
s = json.loads((root / "summary.json").read_text())
paths = {a["role"]: root / a["path"] for a in s["artifact_references"]}
g = json.loads(paths["static_rin_graph"].read_text())
print(paths["static_rin_graph"], g["n_nodes"], "nodes,", g["n_edges"], "edges")
with paths["contact_edges"].open(newline="") as f:
    print(paths["contact_edges"], next(csv.DictReader(f), None))
PY
```

<a id="en-methods"></a>
### Choose methods for a specific measurement

Use the PBC decision above first. RMSD measures displacement from a reference after fitting. RMSF measures the spread of each evaluation atom about its mean position after fitting. Rg weights the selected atoms by mass. PCA is principal component analysis of contact fingerprints.

| YAML `mode` | Accepted `pbc.mode` | Defaults, prerequisites and use |
| --- | --- | --- |
| `basic` | `nonperiodic`, `prepared` | Protein heavy contacts (4.5 Å, minimum frequency 0) and static RIN are mandatory. Automatic protein Rg is conditional on a complete unambiguous molecular roster, source masses and eligible coordinates. No automatic RMSD, RMSF or SASA. |
| `custom` | `nonperiodic`, `prepared` | Choose at least one enabled method. Needed dependencies are inserted. Use for explicit network or structural requests. Missing required inputs or invalid explicit selections can fail the request. |
| `full` | `nonperiodic`, `prepared` | Contacts and static RIN, communities, typed interactions, temporal RIN, fingerprints, PCA and clustering. Rg, Cα RMSF and isolated protein SASA each run when eligible. Insufficient observations, features, fit geometry, elements or optional authorities can produce explained skips. |
| `exploratory` | All three | Defaults to the same contacts/static RIN. Rg is never automatic. RMSD, RMSF, SASA and explicit Rg require individual requests and their inputs. Even prepared and nonperiodic runs retain the Exploratory qualification. |

The preset is expanded first. Global `methods` override only supplied fields, followed by `systems[].method_overrides` for that input. Disabling a needed dependency is an error. Full considers region enrichment with annotations/reference/mapping, physical windows with a physical-time request, windows and `variant_id`, lipid/glycan contacts with matching partner metadata, and comparisons/replica aggregation with supplied compatible groups and evidence. QC (quality control), replay and profile outputs need explicit sources/settings. Full cannot invent an RMSD reference or compute secondary structure.

**Choose one named recipe per pilot.** Start in `analysis-01/` after creating `pilot.yaml` and [saving the result check](#en-pilot). You can select these methods before executing the standard pilot. For `prepared`, complete [external preparation and binding setup](#en-prepared) first. For `nonperiodic`, use genuinely nonperiodic inputs and enter your actual source/protocol declaration. Each choice gets independent YAMLs and roots. Keep `method_overrides` absent in this single-system recipe.

| Choice at the prompt | Measurement and evidence you must supply |
| --- | --- |
| `basic` or `full` | Use the corresponding preset and inspect each method status. Strict Rg eligibility is currently established only for genuinely nonperiodic coordinates with absent/zero cell. On prepared inputs automatic Rg can skip even with valid binding. An explicitly requested strict prepared Rg fails. |
| `network` | Custom communities, typed interactions and temporal RIN with 5-sampled-frame windows/step and 0.25 minimum frequency. Dependencies compute contacts and static RIN. Confirm the protein roster and that these windows answer your question. |
| `structure` | Custom RMSD, RMSF, isolated SASA and explicit `rg.selection: protein`. Requires eligible nonperiodic coordinates and source-proven, finite positive masses for the selected protein. A prepared binding cannot qualify strict Rg. |
| `fit-surface` | Separate Custom request for RMSD, RMSF and isolated SASA, including on suitable prepared inputs. Choose it only if these are the measurements you want. |

The two structural recipes fit corresponding protein Cα atoms, at least three finite, noncollinear points, to the **first selected frame**. RMSD evaluates all selected protein atoms (Å, ≥1 frame). RMSF evaluates each selected Cα (Å, ≥2 observed frames including the first reference). Check one carbon Cα per intended residue, exact ordered atom identities and the reference. An external reference needs both coordinates and the matching ordered atom map. SASA uses the selected protein’s isolated heavy-atom surface (Å², ≥1 observed frame, 1.4 Å probe, 3,840 points, stride 1). It requires source-proven elements with supported radii (`H`, `C`, `N`, `O`, `P`, `S`, `Na`, `Cl`) and finite, noncoincident centers. Hydrogens are excluded by default. A `with_environment` request additionally needs a disjoint `environment_selection`, an explicit `environment_rationale` and established relative placement. Adjust selections, reference, occluders and stride only to match your protocol. Rg is in Å. Inspect the printed YAML before execution.

From `analysis-01/`, run once for the PBC policy and recipe you chose. It saves and prints a complete pilot, for example `prepared-basic-pilot.yaml` with root `results-prepared-basic-pilot`, or `nonperiodic-structure-pilot.yaml`. The mode and all scientific options are explicit in the generator.

```bash
{
read -r -p 'nonperiodic / prepared: ' policy
read -r -p 'basic / network / structure / fit-surface / full: ' recipe
[[ "$policy" = prepared || "$policy" = nonperiodic ]]
declaration=''
if [[ "$policy" = nonperiodic ]]; then
    read -r -p 'Nonperiodic source/protocol / Непериодический источник и протокол: ' declaration
    [[ "$declaration" =~ [^[:space:]] ]]
else
    sha256sum -c prepared/checked.sha256
    sha256sum -c prepared/record.sha256
fi
python -I -B - "$policy" "$recipe" "$declaration" <<'PY'
import sys
from pathlib import Path
import yaml
policy, recipe, declaration = sys.argv[1:]
assert recipe in ("basic", "network", "structure", "fit-surface", "full")
assert recipe != "structure" or policy == "nonperiodic", "Strict prepared Rg unavailable"
cfg = yaml.safe_load(Path("pilot.yaml").read_text())
s, = cfg["systems"]
assert s["frames"] == {"start": 0, "max_frames": 5} and not s.get("method_overrides")
stem = f"{policy}-{recipe}"
if policy == "prepared":
    s["trajectories"] = ["prepared/whole.trr"]
    s["pbc"] = dict(mode=policy, declaration="Intramolecular target documented in prepared/record.txt",
                    preparation_evidence_path="prepared/record.txt")
    s["input_binding_path"] = f"{stem}-pilot.binding.json"
else:
    s["pbc"] = dict(mode=policy, declaration=declaration)
cfg["mode"] = recipe if recipe in ("basic", "full") else "custom"
methods = {}
if recipe == "network":
    methods = dict(communities={}, typed_interactions={},
                   temporal_rin=dict(window_size=5, step_size=5, min_frequency=0.25))
if recipe in ("structure", "fit-surface"):
    ca = "protein and name CA"
    methods = dict(rmsd=dict(fit_selection=ca, evaluation_selection="protein",
                             reference=dict(kind="first_selected")),
                   rmsf=dict(fit_selection=ca, atom_selection=ca, reference=dict(kind="first_selected")),
                   sasa=dict(target_selection="protein", variants=["isolated"], frame_stride=1))
    if recipe == "structure":
        methods["rg"] = dict(selection="protein")
cfg["methods"] = methods
cfg["output"] = dict(root=f"results-{stem}-pilot", overwrite=False)
with open(f"{stem}-pilot.yaml", "x") as f:
    yaml.safe_dump(cfg, f, sort_keys=False)
print(Path(f"{stem}-pilot.yaml").read_text())
PY
stem="$policy-$recipe"
}
```

In the same directory and shell, with `stem` set by that block, run the following. For prepared input it first creates and checks the pilot binding. Expect a validated five-frame result (fewer only if the trajectory is shorter). Inspect all required method statuses, groups, counts and skip reasons before accepting the pilot.

```bash
cfg="$stem-pilot.yaml"
if [[ "$stem" = prepared-* ]]; then
    sha256sum -c prepared/record.sha256
    python -I -B bind.py "$cfg"
fi
mania run --config "$cfg" --dry-run
mania run --config "$cfg"
mania artifacts validate --root "results-$stem-pilot"
python -I -B review.py "$cfg"
```

<a id="en-options-all"></a>
#### Complete a named request

From `analysis-01/` after reviewing its pilot, enter its printed name without `-pilot.yaml`, e.g. `prepared-basic`. In a new terminal first use the [reactivation block](#en-all). This preserves the methods, removes the source cap, updates the output root and, when needed, binds the **new** selector. It plans, runs, validates and checks the all-frame result.

```bash
{
read -r -p 'Pilot name / Имя пилота (e.g. prepared-basic): ' stem
[[ "$stem" =~ ^(nonperiodic|prepared)-(basic|network|structure|fit-surface|full)$ ]]
test -f "$stem-pilot.yaml"
python -I -B check_input.py all
python -I -B - "$stem" <<'PY'
from pathlib import Path
import sys, yaml
stem = sys.argv[1]
cfg = yaml.safe_load(Path(f"{stem}-pilot.yaml").read_text())
s, = cfg["systems"]
assert s.pop("frames") == {"start": 0, "max_frames": 5}
assert cfg["output"] == {"root": f"results-{stem}-pilot", "overwrite": False}
cfg["output"]["root"] = f"results-{stem}-all"
if s["pbc"]["mode"] == "prepared":
    s["input_binding_path"] = f"{stem}-all.binding.json"
with open(f"{stem}-all.yaml", "x") as f:
    yaml.safe_dump(cfg, f, sort_keys=False)
PY
cfg="$stem-all.yaml"
if [[ "$stem" = prepared-* ]]; then
    sha256sum -c prepared/checked.sha256
    sha256sum -c prepared/record.sha256
    python -I -B bind.py "$cfg"
fi
cat "$cfg"
mania run --config "$cfg" --dry-run
mania run --config "$cfg"
mania artifacts validate --root "results-$stem-all"
python -I -B review.py "$cfg"
}
```

<a id="en-prepared"></a>
### Prepare a periodic trajectory for intramolecular measurements

**Scope of this example.** One verified bonded protein molecule, intramolecular contacts or internal fit/surface measurements, all atoms in original TPR order, one raw XTC or coordinate-bearing TRR and a valid periodic cell on every frame. The measurement requires the protein whole within each frame. It does not require continuous diffusion, a particular orientation, or placement of a second molecule. If you need complex assembly, intermolecular distances, environment SASA or an uncertain group, establish and check an appropriate protocol for those groups first. Stop strict analysis while this evidence is missing.

From `analysis-01/` after the input check, with compatible GROMACS (`gmx`, tested with 2023.3) and the analysis environment active, run this block **once** for this scenario. `trjconv -pbc whole` reconstructs broken bonded molecules. The output selection is **System** (all atoms in existing order), with no time filter, fit, centering or subsampling. It writes a separate coordinate trajectory `prepared/whole.trr`. The original copies and TPR are retained. The check compares all frames, ordered timestamps, boxes, per-slot positions modulo the cell, and raw minimum-image versus prepared direct bond lengths. The reported maxima are in Å. [GROMACS trjconv manual](https://manual.gromacs.org/2023.3/onlinehelp/gmx-trjconv.html)

<details><summary>Run the external transformation and check every frame</summary>

```bash
raw=$(cat raw-path.txt)
mkdir prepared
sha256sum input/topol.tpr "$raw" > prepared/original.sha256
gmx --version > prepared/gmx-version.txt
printf 'System\n' | gmx trjconv -s input/topol.tpr -f "$raw" \
    -o prepared/whole.trr -pbc whole -novel -noforce 2>&1 | tee prepared/trjconv.log
gmx check -f prepared/whole.trr 2>&1 | tee prepared/check.log
sha256sum -c prepared/original.sha256
python -I -B - "$raw" <<'PY' | tee prepared/geometry.txt
import sys
import MDAnalysis as mda
import numpy as np
from MDAnalysis.lib.distances import calc_bonds

u, v = (mda.Universe("input/topol.tpr", p) for p in (sys.argv[1], "prepared/whole.trr"))
protein = u.select_atoms("protein")
assert len(protein) and len(protein.fragments) == 1
assert set(protein.indices) == set(protein.fragments[0].indices)
assert len(u.atoms) == len(v.atoms) and len(u.trajectory) == len(v.trajectory) > 0
a, b = protein.bonds.indices.T
assert len(a)
worst = np.zeros(4)
for raw, whole in zip(u.trajectory, v.trajectory, strict=True):
    assert raw.frame == whole.frame and raw.time == whole.time
    box = raw.dimensions
    assert box is not None and np.isfinite(box).all() and (box[:3] > 0).all()
    assert np.array_equal(box, whole.dimensions)
    x, y = raw.positions, whole.positions
    assert np.isfinite(x).all() and np.isfinite(y).all()
    direct = calc_bonds(y[a], y[b])
    periodic = calc_bonds(x[a], x[b], box=box)
    worst = np.maximum(worst, [calc_bonds(x, y, box=box).max(),
                               abs(direct - periodic).max(),
                               calc_bonds(x[a], x[b]).max(), direct.max()])
print("frames, system atoms, protein atoms, protein bonds:",
      len(u.trajectory), len(u.atoms), len(protein), len(a))
print("max A: same-slot displacement modulo cell, bond-length difference,"
      " raw direct bond, prepared direct bond:", *worst)
PY
sha256sum -c prepared/original.sha256
sha256sum input/topol.tpr "$raw" prepared/whole.trr prepared/{gmx-version.txt,trjconv.log,check.log,geometry.txt} > prepared/checked.sha256
```

</details>

Read the group, tool version and command in `prepared/trjconv.log` and `prepared/gmx-version.txt`. Inspect `prepared/check.log` and `prepared/geometry.txt`. Compare slot residuals and bond differences with the precision of the original format and with the expected bonds for your molecule. Inspect frames where the raw molecule straddles the boundary and verify the prepared geometry. Account for relative placement for every group used. An intact protein alone establishes nothing about another chain or occluder. If order, times, molecular integrity or placement are unresolved, stop. Digests bind bytes and cannot settle these scientific questions.

From `analysis-01/` **only after these checks**, enter the actual evidence for the source ordering, frame correspondence, target, integrity, placement and scope. Enter `CONFIRM` only if both orders are verified. This saves the tool, command, group, file digests, measured diagnostics and your assessment in `prepared/record.txt`. No reviewer identity or release decision is inferred.

```bash
{
sha256sum -c prepared/checked.sha256
read -r -p 'Atom/frame source and order / Источник и порядок атомов и кадров: ' lineage
read -r -p 'Target, integrity, placement, limits / Группа, целостность, размещение, ограничения: ' assessment
read -r -p 'Both orders verified / Оба порядка подтверждены (CONFIRM): ' answer
[[ "$answer" = CONFIRM && "$lineage" =~ [^[:space:]] && "$assessment" =~ [^[:space:]] ]]
{
    printf 'gmx trjconv -s input/topol.tpr -f %s -o prepared/whole.trr -pbc whole -novel -noforce\nGroup: System\n' "$(cat raw-path.txt)"
    cat prepared/gmx-version.txt prepared/checked.sha256 prepared/geometry.txt
    printf 'Source/order: %s\nTarget/integrity/placement/limits: %s\nAtom and frame order confirmed by operator.\n' "$lineage" "$assessment"
} > prepared/record.txt
sha256sum prepared/record.txt > prepared/record.sha256
}
```

From the same directory, save the binding recipe below unchanged for this one-file case. MANIA has a strict binding reader and no ordinary GROMACS binding CLI writer. The recipe uses the installed schema and reader. It checks reviewed hashes and writes a new `mania.input_binding.v1` JSON beside the YAML. Each unique role carries a portable relative path, byte count and SHA-256. It includes the topology and the required `raw_trajectory`, `prepared_trajectory` and `preparation_evidence` roles. The identity includes project/system/trajectory/replica, engine and optional labels. The prep section records the protocol, raw/prepared/evidence digests and the confirmed preservation of atom and frame order. The protocol record is evidence authored by the operator. File validation cannot approve its content.

<details><summary>Save the selector-specific binding writer in your workspace</summary>

```bash
cat > bind.py <<'PY'
import hashlib, json, sys
from pathlib import Path
import yaml
from mania.input_binding import InputBinding, read_input_binding
from mania.run_config import RunConfig

cfg = RunConfig.model_validate(yaml.safe_load(Path(sys.argv[1]).read_text()))
s, = cfg.systems
assert s.engine == "gromacs" and s.pbc.mode == "prepared" and s.physical_time is None
prepared, = s.trajectories
roles = {"topology": s.topology, "raw_trajectory": Path(Path("raw-path.txt").read_text().strip()),
         "prepared_trajectory": prepared, "preparation_evidence": s.pbc.preparation_evidence_path}
files, digests = [], {}
for role, path in roles.items():
    with path.open("rb") as f:
        digests[role] = hashlib.file_digest(f, "sha256").hexdigest()
    files.append(dict(role=role, path=path.as_posix(), size_bytes=path.stat().st_size,
                      sha256=digests[role]))
record = roles["preparation_evidence"].read_text()
assert record.endswith("Atom and frame order confirmed by operator.\n")
for role in ("topology", "raw_trajectory", "prepared_trajectory"):
    assert f"{digests[role]}  {roles[role].as_posix()}" in record.splitlines()
body = dict(schema_version="mania.input_binding.v1", kind="mania_input_binding",
            identity=s.identity(cfg.project).to_dict(), files=files, reference=None,
            mapping_sha256=None, temporal_request=s.frames.model_dump(mode="json"),
            preparation=dict(mode="prepared", protocol=record.splitlines()[0],
                atom_order_preserved=True, frame_order_preserved=True,
                raw_sha256=digests["raw_trajectory"], prepared_sha256=digests["prepared_trajectory"],
                evidence_sha256=digests["preparation_evidence"], reviewer=None, note=None))
binding = InputBinding.model_validate_json(json.dumps(body))
dest = s.input_binding_path
assert dest.parent == Path(".")
binding.verify(dest.parent)
with dest.open("x") as f:
    f.write(binding.model_dump_json(indent=2) + "\n")
print(dest, read_input_binding(dest, root=dest.parent).temporal_request)
PY
```

</details>

Continue at [Choose methods](#en-methods) with `prepared` and the intended recipe. The YAML selects `prepared/whole.trr`, `pbc.preparation_evidence_path: prepared/record.txt` and a sibling `input_binding_path`. The pilot binding expands to `start: 0, stop: null, stride: 1, max_frames: 5, indexes: null`. The complete binding changes `max_frames` to `null`. A stale selector fails during planning. Planning checks identity, selector, existence and sizes. Execution verifies the digests, order declarations and selected paths. Preserve the entire evidence directory and both bindings.

For several prepared parts, v1 checks that its single bound prepared path is among the selected trajectories. This does not establish lineage for the other parts. For a continuous prepared measurement, supply a single raw/prepared pair with externally verified maps to the ordered original parts and frames. Stop if that correspondence is unavailable. Separate per-part runs answer per-part questions only.

<a id="en-repeat"></a>
### Analyze a second trajectory

For a second independent replica of the same system and same **unverified** protocol, return to the installation parent with the environment active. This concrete example creates a sibling workspace and copies only the two checks.

```bash
cd "$MANIA_SESSION"
mkdir analysis-02
cd analysis-02
cp ../analysis-01/{check_input.py,review.py} .
```

Stay in `analysis-02/`. Run the [input-copy block](#en-input-copy) here with the **second** TPR and trajectory. With the displayed example IDs, run the block below. It checks the new inputs and writes a pilot with `trajectory-02`, `replica-02` and the selected format. If you personalized the first YAML, use this alternative in `analysis-02/`: run `python -I -B check_input.py pilot`, [write a fresh pilot](#en-write-pilot) and enter the actual project, system and new trajectory/replica IDs. Skip the example-ID block in that case. A new system needs its own `id`. A prepared replica requires its own preparation evidence and bindings.

```bash
python -I -B check_input.py pilot
python -I -B - <<'PY'
from pathlib import Path
import yaml
text = Path("../analysis-01/pilot.yaml").read_text()
s, = yaml.safe_load(text)["systems"]
assert s["pbc"]["mode"] == "unverified" and "input_binding_path" not in s
assert (s["trajectory_id"], s["replica_id"]) == ("trajectory-01", "replica-01")
old = s["trajectories"][0]
for original, new in (("trajectory_id: trajectory-01", "trajectory_id: trajectory-02"),
                      ("replica_id: replica-01", "replica_id: replica-02"),
                      (f"trajectories: [{old}]", "trajectories: [" +
                       Path("raw-path.txt").read_text().strip() + "]")):
    assert text.count(original) == 1
    text = text.replace(original, new)
with open("pilot.yaml", "x") as f:
    f.write(text)
PY
cat pilot.yaml
```

Still in `analysis-02/`, run the [four pilot commands](#en-run-pilot), inspect their results, then the [all-frame block](#en-all) here. Both roots belong to the second workspace. In a fresh terminal select `analysis-02` at the final `cd` of reactivation. Keep the two result sets separate.

<a id="en-help"></a>
### Recover from a failed check

| Symptom or stage | Action |
| --- | --- |
| MDAnalysis missing or wrong build | Reactivate the checked environment. Install `".[md]"` from the chosen checkout in a fresh venv and repeat pip/import/Core checks. |
| TPR unsupported, atom counts differ, or order is unknown | Check the TPR writer and reader versions, original ordered export and matching topology. Stop until correspondence is established. |
| TRR lacks coordinates on a requested frame | Obtain a coordinate-bearing source for exactly that population. Velocity/force records cannot supply positions. |
| YAML/CLI rejected (usually exit 2) | Check indentation, schema, literal paths, keys and preset dependencies. Check which file and workspace you used. |
| Nonperiodic declaration meets a nonzero cell | Reassess the original coordinates and protocol. Preserve the box. Use a qualified prepared route if applicable, or an explicitly unverified Exploratory request for a suitable question. |
| Missing binding, selector/identity/size mismatch, or execution digest/path failure | Compare the YAML with its raw/prepared/evidence sources. Recover original bytes or redo preparation and assessment. Generate a new binding for the actual selector. |
| Empty/ambiguous group, bad fit/reference, missing mass/element | Check the actual selected atoms, their order, element/mass source, geometry and mapping. Select a method supported by that evidence. |
| Output already exists | Choose a fresh workspace or output root. Preserve the earlier result. There is no automatic resume. |
| Run failed or validation failed | Check the exit code, `run.log`, summary, provenance and inventory. Exit 3 commonly means input/preflight, 4 execution or artifact validation, 5 pending QC review, 130 interruption. Inspect any published partial root. Rerun into a fresh root after resolving the cause. |
| `completed_with_skips` | Read each method’s status and reason. If a method you need did not complete, stop and supply its prerequisites. Integrity, a progress bar or exit 0 cannot establish scientific suitability. |

<a id="en-smoke"></a>
### Optional smoke test and other workflows

From the installation parent or either analysis workspace with `MANIA_SESSION` set and the environment active, run once unchanged. This copies only the bundled synthetic two-frame, four-atom Protein Data Bank (PDB) file and Basic YAML to a new `smoke/` directory. Expect completed contacts/static RIN and successful artifact validation. The synthetic PDB example exercises the generic loader and disables Rg.

```bash
(
    cd "$MANIA_SESSION"
    mkdir smoke
    cp MANIA/examples/{basic.yaml,tiny.pdb} smoke/
    cd smoke
    mania run --config basic.yaml --dry-run
    mania run --config basic.yaml
    mania artifacts validate --root results-basic
)
```

Core runs independently of the optional NaPi2b profile, the FAIR project and the external WANIA viewer. A local `mania run` does not submit a Slurm job. Real-input scientific qualification and publication require separate evidence and review. [English guide](docs/eng/README.md) · [Installation](docs/eng/quickstart.md#install) · [Command and scheduler notes](docs/eng/commands.md) · [Qualification](docs/eng/outputs.md#qualification) · [Result recovery after interruption](docs/eng/outputs.md#publication)

**NAMD is a separate workflow.** For full-system NAMD 3.0.3 use `mania prepare-native` per input and inspect original-to-local mappings in `readiness.json`. A verified clock can coexist with missing initialization PDB evidence that blocks atom-order verification and plan generation. For exported PSF/DCD, verify the prepared matching PSF, atom/frame correspondence and loaded chemistry. The file-frame and verified-segment tutorials each read one runtime DCD per input. [Native preparation](docs/eng/namd-inspection.md#native-preparation) · [Inspect an export](docs/eng/namd-inspection.md#synthetic) · [File frames](docs/eng/namd-inspection.md#frame-only) · [Verified segments](docs/eng/namd-inspection.md#verified-segments)

With a missing NAMD parent, `mania diagnose-export` tests candidate assignments while order remains unverified. Conditional local-frame analysis needs the v2 review and `reconstruct acknowledge --review FILE`. External prepared segments have a separate evidence policy. The retained Python clustering API writes `conformation_labels_{condition}.csv` using deterministic k-means on fingerprints or PCA coordinates. Equivalence to notebook PCA-to-k-means remains unverified. [Export diagnostics](docs/eng/diagnose-export.md) · [Reconstruction](docs/eng/reconstruction.md) · [SASA stride](docs/eng/configuration.md#sasa-frame-stride) · [Clustering](docs/eng/science.md#clustering)
