# Load test

Measured on 25 December 2026 at commit `ac3c99a` with `./scripts/loadtest.sh 3 8`.

## Results

Latency in milliseconds. Each figure is the median of three rounds of 8 seconds. The p99 range
shows the lowest and highest round.

| Clients | Request | p50 ms | p95 ms | p99 ms | p99 range | Samples |
|---:|---|---:|---:|---:|---:|---:|
| 1 | healthz (baseline) | 1 | 2 | 3 | 3–3 | 4940 |
| 1 | create | 9 | 13 | 14 | 14–15 | 673 |
| 1 | authorise | 11 | 15 | 17 | 16–19 | 673 |
| 1 | capture | 11 | 15 | 20 | 17–21 | 671 |
| 1 | replay | 5 | 8 | 9 | 9–10 | 672 |
| 8 | healthz (baseline) | 5 | 11 | 53 | 27–92 | 4757 |
| 8 | create | 13 | 18 | 23 | 21–24 | 3743 |
| 8 | authorise | 14 | 20 | 25 | 25–28 | 3746 |
| 8 | capture | 14 | 20 | 29 | 25–29 | 3743 |
| 8 | replay | 8 | 12 | 16 | 16–16 | 3741 |
| 32 | healthz (baseline) | 37 | 156 | 225 | 221–258 | 3474 |
| 32 | create | 58 | 268 | 412 | 375–524 | 2250 |
| 32 | authorise | 56 | 258 | 391 | 346–394 | 2256 |
| 32 | capture | 59 | 250 | 402 | 344–490 | 2255 |
| 32 | replay | 42 | 260 | 386 | 367–470 | 2256 |

| Clients | Payment requests/s, median | Range |
|---:|---:|---:|
| 1 | 113 | 104–119 |
| 8 | 629 | 611–632 |
| 32 | 387 | 341–399 |

There were no errors in any round. The ledger balanced each time, with exactly two postings
per captured payment, so none of the replays moved money.

## What the numbers say

- **Up to 8 clients** the results are steady: payment p99 stays below 30 ms in every round.
- **At 32 clients** latency rises and throughput does not. One API process is past its limit
  here. The rounds also differ widely, so treat this row as "overloaded", not as a precise figure.
- `healthz` does no database work, yet it slows down too. Much of the time under load is
  therefore spent in the HTTP server and the load generator rather than in Postgres.
- A replay costs less than the original request, because it only reads the saved response.

## Method

- **Hardware:** Intel Core Ultra 9 285H laptop, 16 logical CPUs, 15 GiB available to WSL2. It ran on
  mains power with the Balanced power plan, with a few desktop apps open. Power matters: an earlier run on
  battery, at commit `baf2039`, managed 316 payment requests per second with 8 clients.
- **Software:** Docker 29.1.3 in WSL2, PostgreSQL 17.12 with default settings, one API process with up
  to 20 database connections, one webhook worker. Everything ran on the same machine, including the
  load generator, so they competed for CPU and no real network was involved.
- **Workload:** each client pays for one order after another: create, authorise, capture, then the same
  capture again with the same key. Chaos was off and the merchant had no webhook URL.
- **Closed loop:** a client waits for each answer before sending its next request. The figures describe
  latency at a given number of clients. They do not predict latency at a fixed arrival rate, where
  requests keep coming while others are stuck.
- **Sampling:** one second of warm-up is discarded. Percentiles use the nearest-rank method, so each one is
  a latency that really occurred. With one client a round has only about 140 samples per request type,
  so its p99 is close to the slowest request.
- **Order:** every round runs all three levels, which spreads the effect of a growing database.

The load test also found a bug. An earlier run stopped with two HTTP 422 errors, because the guard
against card numbers refused about 1 in 900 order references made from random UUIDs. It was fixed, with a
regression test, before the results above were measured.

## Raw output

```text
Commit:   ac3c99a
CPU:      Intel(R) Core(TM) Ultra 9 285H, 16 logical CPUs visible
Memory:   15Gi
Kernel:   Linux 6.18.58.1-microsoft-standard-WSL2
Docker:   29.1.3
Postgres: postgres (PostgreSQL) 17.12
Setup:     1 API process, 1 worker, all containers on this machine

Round 1: 1 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)        1586     793.0      1.13      2.03      2.53     16.17
create                     209      26.1      9.83     13.05     14.86     15.84
authorise                  209      26.1     11.01      15.7     16.84     24.75
capture                    209      26.1     11.53     15.94     21.39      22.8
replay                     209      26.1      5.78      8.01      8.84      8.94
104.5 payment requests/s, 236 payments captured, errors: none, ledger balanced

Round 1: 8 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)        1497     748.5      5.24     11.14     53.47   1190.73
create                    1264     158.0     12.63     17.71     23.35     58.16
authorise                 1263     157.9     13.95     19.24     25.04      54.3
capture                   1263     157.9     14.08     20.01     25.27     40.94
replay                    1263     157.9      7.77     12.08     16.45     54.02
631.6 payment requests/s, 1422 payments captured, errors: none, ledger balanced

Round 1: 32 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)        1184     592.0     37.36     156.3    225.05    401.59
create                     798      99.8     56.75    267.99    375.07    502.15
authorise                  799      99.9     56.28     214.3    346.37    550.73
capture                    799      99.9     58.75    233.91    343.78     530.4
replay                     796      99.5     42.15    227.62    367.15    500.13
399.0 payment requests/s, 908 payments captured, errors: none, ledger balanced

Round 2: 1 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)        1658     829.0      1.05      2.06      2.63     21.82
create                     238      29.8      8.91     12.19     14.46     16.67
authorise                  238      29.8      9.75     14.51     16.38      18.0
capture                    237      29.6     10.06      14.9     16.77     17.98
replay                     237      29.6      5.17      7.32      8.97      10.2
118.8 payment requests/s, 266 payments captured, errors: none, ledger balanced

Round 2: 8 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)        1621     810.5      5.95     11.74      91.9    700.51
create                    1221     152.6     12.94     19.48     24.08     44.04
authorise                 1223     152.9     14.35     20.73      27.7     45.98
capture                   1222     152.8      14.6     20.23     28.81     44.45
replay                    1221     152.6       8.1     12.49     15.59     36.09
610.9 payment requests/s, 1348 payments captured, errors: none, ledger balanced

Round 2: 32 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)        1050     525.0     41.51    171.43     258.4    504.28
create                     680      85.0      67.2    288.85    523.63    678.85
authorise                  684      85.5     60.26    257.96    394.24     494.7
capture                    681      85.1     65.94    264.27    490.33    681.54
replay                     685      85.6     50.14    287.38    470.36    711.99
341.2 payment requests/s, 791 payments captured, errors: none, ledger balanced

Round 3: 1 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)        1696     848.0      1.05      2.03      2.58      19.1
create                     226      28.2      9.38     13.04     14.12     15.32
authorise                  226      28.2     10.53     15.15     18.95     21.55
capture                    225      28.1     10.59     15.28     20.03      22.0
replay                     226      28.2      5.45      7.97      9.82     11.85
112.9 payment requests/s, 252 payments captured, errors: none, ledger balanced

Round 3: 8 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)        1639     819.5      4.35     10.65     26.53    853.53
create                    1258     157.2      12.7     17.76     21.42     44.31
authorise                 1260     157.5     14.04     19.67     25.47     65.31
capture                   1258     157.2     14.06     19.79     29.47     61.68
replay                    1257     157.1      7.78     11.93     15.84     51.95
629.1 payment requests/s, 1407 payments captured, errors: none, ledger balanced

Round 3: 32 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)        1240     620.0     35.28    144.51    221.28    401.27
create                     772      96.5     57.74    240.09    411.78    510.47
authorise                  773      96.6      53.6    265.65    390.51    514.11
capture                    775      96.9      58.8    250.21    401.89     609.1
replay                     775      96.9     42.45    260.39    386.09    614.45
386.9 payment requests/s, 877 payments captured, errors: none, ledger balanced
```
