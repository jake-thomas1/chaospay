# Load test

Measured on 25 December 2026 at commit `baf2039` with `./scripts/loadtest.sh 3 8`.

## Results

Latency in milliseconds. Each figure is the median of three rounds of 8 seconds. The p99 range
shows the lowest and highest round.

| Clients | Request | p50 ms | p95 ms | p99 ms | p99 range | Samples |
|---:|---|---:|---:|---:|---:|---:|
| 1 | healthz (baseline) | 2 | 3 | 4 | 4–5 | 2690 |
| 1 | create | 14 | 19 | 21 | 20–22 | 416 |
| 1 | authorise | 16 | 21 | 24 | 24–27 | 415 |
| 1 | capture | 17 | 23 | 24 | 21–29 | 416 |
| 1 | replay | 9 | 12 | 14 | 12–14 | 417 |
| 8 | healthz (baseline) | 11 | 14 | 19 | 15–22 | 3489 |
| 8 | create | 24 | 32 | 36 | 36–38 | 1908 |
| 8 | authorise | 29 | 37 | 43 | 40–46 | 1912 |
| 8 | capture | 29 | 36 | 41 | 41–47 | 1908 |
| 8 | replay | 17 | 23 | 28 | 25–28 | 1909 |
| 32 | healthz (baseline) | 67 | 261 | 383 | 364–419 | 1993 |
| 32 | create | 103 | 356 | 465 | 161–695 | 1567 |
| 32 | authorise | 102 | 371 | 545 | 175–685 | 1572 |
| 32 | capture | 102 | 352 | 589 | 234–734 | 1568 |
| 32 | replay | 77 | 364 | 522 | 145–623 | 1559 |

| Clients | Payment requests/s, median | Range |
|---:|---:|---:|
| 1 | 69 | 68–72 |
| 8 | 316 | 313–325 |
| 32 | 257 | 220–306 |

There were no errors in any round. The ledger balanced each time, with exactly two postings
per captured payment, so none of the replays moved money.

## What the numbers say

- **Up to 8 clients** the results are steady: p99 stays below 50 ms in every round.
- **At 32 clients** latency rises and throughput does not. One API process is past its limit
  here. The rounds also differ widely, so treat this row as "overloaded", not as a precise figure.
- `healthz` does no database work, yet it slows down too. Much of the time under load is
  therefore spent in the HTTP server and the load generator rather than in Postgres.
- A replay costs less than the original request, because it only reads the saved response.

## Method

- **Hardware:** Intel Core Ultra 9 285H laptop, 16 logical CPUs, 15 GiB available to WSL2. It ran on
  battery with the Balanced power plan, and a web browser was open. Mains power may give
  different results.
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
Commit:   baf2039
CPU:      Intel(R) Core(TM) Ultra 9 285H, 16 logical CPUs visible
Memory:   15Gi
Kernel:   Linux 6.18.58.1-microsoft-standard-WSL2
Docker:   29.1.3
Postgres: postgres (PostgreSQL) 17.12
Setup:     1 API process, 1 worker, all containers on this machine

Round 1: 1 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)         902     451.0      2.07      3.23      4.42     26.73
create                     135      16.9     14.28     19.29     21.17     22.03
authorise                  135      16.9      16.8     22.63     24.49     33.63
capture                    135      16.9     17.64     24.95      29.2     35.25
replay                     135      16.9      8.99     11.99     13.59     13.87
67.5 payment requests/s, 150 payments captured, errors: none, ledger balanced

Round 1: 8 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)        1242     621.0     10.54     14.17     21.54   1356.99
create                     651      81.4     23.98      32.0     35.85      54.1
authorise                  651      81.4     27.95     36.35     39.76     44.86
capture                    648      81.0     28.32     35.59      40.7     61.15
replay                     652      81.5     16.14     21.76     24.81     29.05
325.2 payment requests/s, 731 payments captured, errors: none, ledger balanced

Round 1: 32 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)         656     328.0     66.64    260.71    382.56    531.51
create                     616      77.0     99.46    136.69    160.81    318.27
authorise                  610      76.2     114.0    147.27    175.39    201.72
capture                    609      76.1    115.27    157.56    234.42    388.88
replay                     617      77.1     77.32    116.66    144.57    360.81
306.5 payment requests/s, 681 payments captured, errors: none, ledger balanced

Round 2: 1 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)         877     438.5      2.12      3.34      4.86     22.53
create                     144      18.0     13.68     17.84     20.25     24.12
authorise                  143      17.9      16.3     19.94     23.78      24.0
capture                    144      18.0     16.57     20.93     21.47     22.46
replay                     144      18.0      8.47     11.43     11.93     12.67
71.9 payment requests/s, 162 payments captured, errors: none, ledger balanced

Round 2: 8 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)        1210     605.0     11.13     15.23     19.44     33.67
create                     624      78.0     24.81     32.66     36.48     97.64
authorise                  628      78.5     28.53     38.66     45.78    102.68
capture                    627      78.4     29.29     36.32     40.86     99.14
replay                     624      78.0     16.72     22.91     27.61     74.04
312.9 payment requests/s, 703 payments captured, errors: none, ledger balanced

Round 2: 32 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)         683     341.5     67.29    242.64    418.98    638.29
create                     513      64.1    102.83    355.82    464.81    781.76
authorise                  519      64.9    101.88    371.22    544.55    936.89
capture                    517      64.6    102.42    351.65    589.06    897.48
replay                     508      63.5      75.3    363.55     623.3   1042.44
257.1 payment requests/s, 598 payments captured, errors: none, ledger balanced

Round 3: 1 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)         911     455.5      2.05      3.13       4.1     22.17
create                     137      17.1     14.46     19.01     22.03     23.97
authorise                  137      17.1     16.45      21.3     26.75     31.58
capture                    137      17.1      17.4     22.56     23.89     26.07
replay                     138      17.2       8.7     12.22     13.58     14.09
68.6 payment requests/s, 155 payments captured, errors: none, ledger balanced

Round 3: 8 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)        1037     518.5      9.22     12.51     14.79     32.81
create                     633      79.1     24.49     32.17     38.09     45.14
authorise                  633      79.1     28.52     37.31     43.04     55.24
capture                    633      79.1     28.69     38.41     47.07     51.96
replay                     633      79.1     16.71     23.07     27.91     39.38
316.5 payment requests/s, 713 payments captured, errors: none, ledger balanced

Round 3: 32 concurrent client(s), 8 s measured
operation             requests     req/s    p50 ms    p95 ms    p99 ms    max ms
healthz (baseline)         654     327.0     71.96    264.39    363.82    555.49
create                     438      54.8     117.3    513.45    694.56   1119.17
authorise                  443      55.4     71.95    394.83    684.84    722.78
capture                    442      55.2      89.0    448.78    734.38   1571.45
replay                     434      54.2     81.15    385.65    522.29    783.03
219.6 payment requests/s, 502 payments captured, errors: none, ledger balanced
```
