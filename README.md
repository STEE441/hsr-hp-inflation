# hsr-hp-inflation

Tracks the **HP** of **Honkai: Star Rail** endgame modes (**Memory of Chaos / Odyssey / Apocalyptic Shadow / Anomaly Arbitration**) at the **highest difficulty of each live-server version**. Provides **inflation curves**, **period-over-period inflation rates**, **multipliers relative to a baseline**, **exponential/linear fitting**, **turning-point detection** and **inflation acceleration analysis**. **Pure Fiction**, discontinued from **v4.8**, is kept under an **Archive** entry with its historical curves and details still viewable.

**Data source:** [nanoka.cc](https://hsr.nanoka.cc/maze/) (static JSON, live-server versions only)

---

Verfolgt die **HP** der Endgame-Modi von **Honkai: Star Rail** (**Gedächtnis des Chaos / Odyssee / Apokalyptischer Schatten / Anomalie-Arbitration**) auf der **höchsten Schwierigkeitsstufe jeder Live-Server-Version**. Bietet **Inflationskurven**, **Inflationsraten gegenüber der Vorperiode**, **Multiplikatoren relativ zu einer Basis**, **exponentielle/lineare Anpassung**, **Wendepunkterkennung** und **Analyse der Inflationsbeschleunigung**. **Reine Fiktion**, die ab **Version 4.8** nicht mehr aktualisiert wird, bleibt als **Archiv**-Eintrag mit ihren historischen Kurven und Details abrufbar.

**Datenquelle:** [nanoka.cc](https://hsr.nanoka.cc/maze/) (statisches JSON, nur Live-Server-Versionen)

---

Отслеживает **HP** эндгейм-режимов **Honkai: Star Rail** (**Воспоминания о хаосе / Одиссея / Апокалиптическая тень / Аномальный арбитраж**) на **максимальной сложности каждой версии официального сервера**. Строит **кривые инфляции**, **показатели инфляции к предыдущему периоду**, **множители относительно базовой версии**, **экспоненциальную/линейную аппроксимацию**, **поиск точек перелома** и **анализ ускорения инфляции**. **Чистая беллетристика**, обновление которой прекращено с **версии 4.8**, сохранена в разделе **«Архив»**: исторические кривые и подробности по-прежнему доступны.

**Источник данных:** [nanoka.cc](https://hsr.nanoka.cc/maze/) (статический JSON, только версии официального сервера)

## Directory Structure

```
hsr-hp-inflation/
├── index.html                     # frontend page (ECharts + math analysis + HD export)
├── data/
│   ├── health_data.json           # scraper output (structured data)
│   ├── health_data.js             # same content as JS (loaded by the page)
│   └── overrides.json             # manual correction overlay (separate from auto scraping)
├── scripts/
│   ├── scraper.py                 # scraping + HP calculation + safe write
│   └── validate.py                # data integrity validation (prevents bad data from going live)
└── .github/workflows/scrape.yml   # scheduled scrape twice a day (GitHub Actions)
```
