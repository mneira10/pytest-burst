# Cold timings in milliseconds

Each cell shows **first setup / exit**. Counts are per engine and exclude references.

## Median or single observation

| Shape | Scope | Added | n | Serial | xdist | pytest + Burst | Native burst |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| light | focused | 0 | 30 | 118.0 / 140.7 | 282.8 / 343.9 | 238.6 / 300.5 | 239.6 / 301.4 |
| light | focused | 100,000 | 30 | 235.4 / 260.7 | 405.6 / 470.3 | 359.3 / 423.8 | 360.1 / 424.6 |
| light | full | 0 | 30 | 128.9 / 206.8 | 289.3 / 400.9 | 238.7 / 347.6 | 238.8 / 347.6 |
| skew | focused | 0 | 30 | 116.0 / 138.4 | 279.5 / 341.4 | 236.5 / 298.0 | 237.2 / 298.9 |
| skew | focused | 100,000 | 30 | 235.5 / 260.8 | 403.2 / 468.9 | 357.7 / 422.3 | 358.8 / 424.1 |
| skew | full | 0 | 30 | 127.6 / 531.0 | 287.7 / 565.5 | 236.9 / 671.8 | 236.9 / 672.3 |

## p95

| Shape | Scope | Added | n | Serial | xdist | pytest + Burst | Native burst |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| light | focused | 0 | 30 | 122.5 / 149.4 | 297.6 / 359.2 | 263.8 / 326.0 | 253.5 / 321.5 |
| light | focused | 100,000 | 30 | 259.4 / 284.0 | 419.2 / 494.9 | 389.0 / 459.3 | 369.9 / 436.0 |
| light | full | 0 | 30 | 145.0 / 237.8 | 310.4 / 421.0 | 259.7 / 363.8 | 262.0 / 382.9 |
| skew | focused | 0 | 30 | 122.6 / 145.6 | 291.8 / 354.6 | 248.2 / 311.8 | 253.1 / 329.8 |
| skew | focused | 100,000 | 30 | 242.8 / 271.5 | 429.5 / 511.1 | 385.5 / 475.4 | 371.8 / 441.1 |
| skew | full | 0 | 30 | 134.2 / 543.4 | 307.2 / 584.8 | 251.9 / 691.9 | 249.8 / 689.5 |

## Change in first setup after adding 100,000 tests

Expanded minus base, computed before rounding. Focused rows compare medians.

| Shape | Scope | Serial | xdist | pytest + Burst | Native burst |
| --- | --- | ---: | ---: | ---: | ---: |
| light | focused | +117.4 | +122.8 | +120.7 | +120.5 |
| skew | focused | +119.5 | +123.7 | +121.2 | +121.6 |

## Host load during samples

One-minute load range across runners and median estimated logical CPUs
busy elsewhere during each runner’s invocations, including copy and validation.

| Shape | Scope | Added | Load range | Serial | xdist | pytest + Burst | Native burst |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| light | focused | 0 | 1.7–1.9 | 0.07 | 0.06 | 0.07 | 0.10 |
| light | focused | 100,000 | 1.5–1.7 | 0.03 | 0.05 | 0.05 | 0.04 |
| light | full | 0 | 1.8–2.1 | 0.09 | 0.06 | 0.07 | 0.06 |
| skew | focused | 0 | 1.0–1.2 | 0.07 | 0.06 | 0.05 | 0.05 |
| skew | focused | 100,000 | 1.1–1.3 | 0.07 | 0.08 | 0.05 | 0.05 |
| skew | full | 0 | 1.0–1.5 | 0.04 | 0.05 | 0.04 | 0.04 |
