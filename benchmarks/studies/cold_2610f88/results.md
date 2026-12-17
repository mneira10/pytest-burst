# Cold timings in milliseconds

Each cell shows **first setup / exit**. Counts are per engine and exclude references.

Expanded full suites have one observation each. The base large-file full
suite has five. Only 30-run groups get a nearest-rank p95.

## Median or single observation

| Shape | Scope | Added | n | Serial | xdist | pytest + Burst | Native burst |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| large-file | focused | 0 | 30 | 309.2 / 356.6 | 477.5 / 584.0 | 430.6 / 520.8 | 430.5 / 517.5 |
| large-file | focused | 100,000 | 30 | 442.8 / 492.5 | 611.5 / 716.6 | 565.6 / 656.4 | 566.4 / 656.4 |
| large-file | full | 0 | 5 | 428.0 / 6,254.7 | 662.1 / 6,883.3 | 553.4 / 8,457.9 | 558.3 / 8,388.6 |
| large-file | full | 100,000 | 1 | 5,124.1 / 58,362.2 | 5,911.4 / 66,095.9 | 371.3 / 129,258.3 | 366.0 / 134,158.4 |
| light | focused | 0 | 30 | 251.6 / 330.9 | 563.6 / 829.6 | 546.2 / 797.3 | 455.5 / 782.3 |
| light | focused | 100,000 | 30 | 519.5 / 647.8 | 1,248.8 / 1,482.0 | 1,048.9 / 1,307.3 | 884.3 / 1,184.8 |
| light | full | 0 | 30 | 187.1 / 318.8 | 464.6 / 735.4 | 370.9 / 613.1 | 325.7 / 552.7 |
| light | full | 100,000 | 1 | 5,412.3 / 54,988.6 | 5,577.8 / 67,612.7 | 420.6 / 155,477.1 | 980.6 / 167,706.3 |
| skew | focused | 0 | 30 | 145.7 / 181.9 | 351.2 / 448.6 | 299.5 / 391.2 | 297.5 / 392.4 |
| skew | focused | 100,000 | 30 | 271.7 / 307.1 | 467.6 / 552.7 | 413.3 / 498.1 | 411.5 / 499.7 |
| skew | full | 0 | 30 | 266.5 / 829.6 | 655.0 / 1,161.0 | 502.3 / 1,163.8 | 492.2 / 1,128.6 |
| skew | full | 100,000 | 1 | 4,659.1 / 53,905.7 | 6,939.3 / 63,312.8 | 366.4 / 129,130.3 | 362.4 / 130,646.5 |

## p95

| Shape | Scope | Added | n | Serial | xdist | pytest + Burst | Native burst |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| large-file | focused | 0 | 30 | 497.8 / 717.8 | 1,091.1 / 1,190.4 | 979.1 / 1,064.8 | 1,104.2 / 1,190.7 |
| large-file | focused | 100,000 | 30 | 496.7 / 593.5 | 656.2 / 921.2 | 889.3 / 984.2 | 1,118.5 / 1,206.5 |
| light | focused | 0 | 30 | 477.5 / 623.7 | 1,229.2 / 1,396.0 | 1,076.5 / 1,235.5 | 1,082.3 / 1,260.3 |
| light | focused | 100,000 | 30 | 1,070.7 / 1,199.7 | 1,612.7 / 1,907.6 | 1,425.6 / 1,716.9 | 1,456.8 / 1,745.7 |
| light | full | 0 | 30 | 682.5 / 836.2 | 1,016.6 / 1,263.7 | 826.8 / 1,132.5 | 901.3 / 1,143.0 |
| skew | focused | 0 | 30 | 244.9 / 308.4 | 527.7 / 648.4 | 491.1 / 626.4 | 494.7 / 650.1 |
| skew | focused | 100,000 | 30 | 778.0 / 810.0 | 771.2 / 859.8 | 450.8 / 535.3 | 1,026.2 / 1,133.2 |
| skew | full | 0 | 30 | 675.8 / 1,211.7 | 1,036.8 / 1,452.2 | 835.4 / 1,517.6 | 853.0 / 1,495.3 |

## Change in first setup after adding 100,000 tests

Expanded minus base, computed before rounding. Focused rows compare medians.
Full rows compare a **single expanded run** with the base median.

| Shape | Scope | Serial | xdist | pytest + Burst | Native burst |
| --- | --- | ---: | ---: | ---: | ---: |
| large-file | focused | +133.6 | +134.0 | +135.0 | +135.9 |
| large-file | full | +4,696.1 | +5,249.3 | -182.2 | -192.3 |
| light | focused | +267.9 | +685.2 | +502.7 | +428.8 |
| light | full | +5,225.2 | +5,113.2 | +49.7 | +654.9 |
| skew | focused | +126.0 | +116.4 | +113.7 | +114.0 |
| skew | full | +4,392.6 | +6,284.3 | -136.0 | -129.8 |

## Host load during samples

One-minute load range across runners and median estimated logical CPUs
busy elsewhere during each runner’s invocations, including copy and validation.

| Shape | Scope | Added | Load range | Serial | xdist | pytest + Burst | Native burst |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| large-file | focused | 0 | 2.4–3.6 | 0.08 | 0.14 | 0.11 | 0.07 |
| large-file | focused | 100,000 | 2.1–2.4 | 0.07 | 0.07 | 0.07 | 0.06 |
| large-file | full | 0 | 3.5–4.7 | 1.36 | 1.61 | 1.19 | 1.24 |
| large-file | full | 100,000 | 1.5–3.3 | 0.09 | 0.16 | 0.18 | 0.18 |
| light | focused | 0 | 6.9–11.0 | 9.29 | 9.14 | 9.07 | 9.82 |
| light | focused | 100,000 | 11.6–13.9 | 11.36 | 12.18 | 12.29 | 11.57 |
| light | full | 0 | 7.1–8.4 | 4.89 | 5.55 | 5.91 | 5.29 |
| light | full | 100,000 | 3.0–6.5 | 0.72 | 2.73 | 4.61 | 4.78 |
| skew | focused | 0 | 7.3–10.8 | 2.64 | 2.56 | 3.18 | 3.15 |
| skew | focused | 100,000 | 4.8–7.3 | 2.08 | 2.08 | 2.09 | 2.09 |
| skew | full | 0 | 10.6–11.9 | 9.47 | 10.01 | 9.64 | 9.20 |
| skew | full | 100,000 | 1.7–2.7 | 0.10 | 0.15 | 0.15 | 0.20 |
