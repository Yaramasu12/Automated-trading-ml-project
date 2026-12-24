# Premium-regime filter: chosen in-sample (2019-2022), judged out-of-sample (2023-2026)


## NIFTY  (condor, hold 5, sd 1.0, spread 1.0 pts/leg; 2019-03-11 .. 2026-11-04)

| filter (trailing-60d median premium >=) | in-sample 2019-22 | OUT-OF-SAMPLE 2023-26 | OOS 2024-26 only (thin era) |
|---|---|---|---|
| none (always trade) |   8.05% DD   5.0% Sh  1.37 n=100 |   3.80% DD   3.5% Sh  1.09 n= 51 |   2.48% DD   3.5% Sh  0.69 n= 37 |
| >= 0 pts |   7.66% DD   5.5% Sh  1.33 n= 98 |   3.85% DD   3.6% Sh  1.14 n= 47 |   2.51% DD   3.6% Sh  0.73 n= 33 |
| >= 1 pts |   7.63% DD   6.0% Sh  1.37 n= 93 |   3.46% DD   3.6% Sh  1.06 n= 45 |   1.98% DD   3.6% Sh  0.60 n= 31 |
| >= 2 pts |   8.16% DD   5.0% Sh  1.49 n= 87 |   2.34% DD   3.6% Sh  0.78 n= 35 |   0.67% DD   3.6% Sh  0.23 n= 22 |
| >= 3 pts |   7.33% DD   4.6% Sh  1.38 n= 76 |   0.99% DD   2.2% Sh  0.50 n=  9 |   0.79% DD   2.2% Sh  0.36 n=  7 |
| >= 4 pts |   5.09% DD   4.7% Sh  1.06 n= 59 |   0.00% DD   0.0% Sh  0.00 n=  0 |   0.00% DD   0.0% Sh  0.00 n=  0 |

theta chosen on 2019-22 data only: **>= 2 pts** -> OOS   2.34% DD   3.6% Sh  0.78 n= 35  |  unfiltered OOS   3.80% DD   3.5% Sh  1.09 n= 51

## BANKNIFTY  (condor, hold 10, sd 1.0, spread 1.5 pts/leg; 2019-03-11 .. 2026-11-04)

| filter (trailing-60d median premium >=) | in-sample 2019-22 | OUT-OF-SAMPLE 2023-26 | OOS 2024-26 only (thin era) |
|---|---|---|---|
| none (always trade) |  11.80% DD   9.1% Sh  1.71 n= 83 |   0.83% DD   9.2% Sh  0.16 n= 59 |  -1.31% DD   9.2% Sh -0.17 n= 38 |
| >= 0 pts |   8.68% DD  10.9% Sh  1.23 n= 81 |   3.35% DD   6.2% Sh  0.64 n= 52 |   1.79% DD   6.1% Sh  0.38 n= 31 |
| >= 1 pts |  11.42% DD   9.2% Sh  1.66 n= 80 |   3.72% DD   8.5% Sh  0.74 n= 48 |   2.42% DD   8.5% Sh  0.52 n= 27 |
| >= 2 pts |  10.59% DD   9.2% Sh  1.55 n= 77 |   2.68% DD   7.2% Sh  0.64 n= 40 |   1.06% DD   7.2% Sh  0.32 n= 19 |
| >= 3 pts |   9.83% DD   8.9% Sh  1.44 n= 71 |   2.78% DD   4.8% Sh  0.71 n= 34 |   1.13% DD   4.8% Sh  0.40 n= 13 |
| >= 4 pts |   7.23% DD   9.1% Sh  1.16 n= 64 |   1.38% DD   3.9% Sh  0.52 n= 14 |   0.00% DD   0.0% Sh  0.00 n=  0 |

theta chosen on 2019-22 data only: **>= 1 pts** -> OOS   3.72% DD   8.5% Sh  0.74 n= 48  |  unfiltered OOS   0.83% DD   9.2% Sh  0.16 n= 59

## FINNIFTY  (condor, hold 10, sd 1.0, spread 2.0 pts/leg; 2021-01-11 .. 2026-11-04)

| filter (trailing-60d median premium >=) | in-sample 2019-22 | OUT-OF-SAMPLE 2023-26 | OOS 2024-26 only (thin era) |
|---|---|---|---|
| none (always trade) |  11.43% DD   8.0% Sh  1.93 n= 43 |   1.25% DD  15.6% Sh  0.26 n= 69 |  -1.22% DD  15.6% Sh -0.21 n= 48 |
| >= 0 pts |   6.34% DD   8.7% Sh  0.99 n= 41 |   2.14% DD  15.3% Sh  0.42 n= 65 |  -0.39% DD  15.3% Sh -0.05 n= 45 |
| >= 1 pts |   6.34% DD   8.7% Sh  0.99 n= 41 |   3.94% DD   8.5% Sh  0.81 n= 61 |   1.98% DD   8.5% Sh  0.46 n= 41 |
| >= 2 pts |   6.34% DD   8.7% Sh  0.99 n= 41 |   3.93% DD   6.4% Sh  0.86 n= 55 |   1.97% DD   6.4% Sh  0.50 n= 35 |
| >= 3 pts |   6.34% DD   8.7% Sh  0.99 n= 41 |   3.97% DD   4.8% Sh  0.88 n= 49 |   2.01% DD   4.8% Sh  0.53 n= 29 |
| >= 4 pts |   9.66% DD   5.3% Sh  1.78 n= 38 |   2.14% DD   7.6% Sh  0.52 n= 45 |  -0.13% DD   7.6% Sh -0.02 n= 24 |

theta chosen on 2019-22 data only: **>= 4 pts** -> OOS   2.14% DD   7.6% Sh  0.52 n= 45  |  unfiltered OOS   1.25% DD  15.6% Sh  0.26 n= 69

## Where each index's premium stands today

| index | as of | ATM-IV30 % | premium today (pts) | trailing-60d median (pts) | chosen theta | filter says |
|---|---|---|---|---|---|---|
| NIFTY | 2026-11-04 | 13.06 | -2.54 | -0.72 | 2 | STAND ASIDE |
| BANKNIFTY | 2026-11-04 | 13.37 | +1.19 | +1.79 | 1 | TRADE |
| FINNIFTY | 2026-11-04 | 16.01 | -0.12 | +5.64 | 4 | TRADE |