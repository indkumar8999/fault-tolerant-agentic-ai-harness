# Benchmarks

Measured on 2026-12-27 on a MacBook with an Apple M2 (8 cores) and 16 GB of memory, with Python
3.13 and PostgreSQL 14.19. The workers and the database shared the machine. Expect different
numbers on a server.

Run them yourself with `python benchmarks/bench.py`, which takes about a minute and needs no API
key. Models and tools are stand-ins that wait for a fixed time. The harness, the database and the
worker processes are real.

## Recovery time

A worker process is killed with `SIGKILL` during a tool call, while another worker is running. This
is the time until the second worker picks up the run.

| Lease | Fastest | Median | p95 | Slowest | Recovered |
|---|---|---|---|---|---|
| 2 s | 1.4 s | 2.0 s | 3.1 s | 3.1 s | 20 of 20 |
| 5 s | 3.8 s | 4.6 s | 5.0 s | 5.0 s | 20 of 20 |
| 15 s (the setting in `harness.yaml`) | 11.1 s | 13.5 s | 14.5 s | 14.5 s | 20 of 20 |

**The lease length sets the recovery time.** A shorter lease recovers sooner, but a worker that is
only slow, not dead, is more likely to lose its run. Each row comes from 5 kills with 4 runs each,
and runs killed together recover together, so treat p95 as rough.

## Time added to each step

The model and tool take no time here, so all of it is the harness.

| | First 20 steps, median | p95 | Steps 150 to 200, median |
|---|---|---|---|
| Every commit forced to the drive (`--full-flush`) | 21.0 ms | 25.0 ms | 20.0 ms |
| macOS default, which can lose recent commits in a power cut | 1.5 ms | 1.6 ms | 3.4 ms |

**Quote the first row.** Almost all of its time is waiting for the drive. The second row shows the
rest of the work, which grows slowly because each step rereads the run's history.

## Throughput

Each run has 5 steps. Each decision takes 0.4 s and each tool call 0.1 s, and a worker handles 20
runs at once. "Ideal" is what those waits alone would allow. macOS default flushing.

| Worker processes | Runs per minute | Steps per second | Share of ideal |
|---|---|---|---|
| 1 | 382 | 32 | 92% |
| 2 | 781 | 65 | 94% |
| 4 | 1,529 | 127 | 92% |
| 8 | 3,136 | 261 | 95% |

Adding workers scales almost evenly up to 8 processes, or 160 runs at once. No run was claimed
twice.

## Ceiling

With no waiting at all, how many steps per second can this machine save?

| Worker processes | macOS default | Forced to the drive |
|---|---|---|
| 1 | 863 | 274 |
| 2 | 1,692 | 641 |
| 4 | 1,845 | 1,292 |
| 6 | 1,794 | 1,690 |

It levels off at about 1,700 to 1,800 steps per second, where the laptop itself is the likely limit.

## What this doesn't show

- Real models, whose replies are slower and vary far more
- A database on another machine, which adds network time to every commit
- Large tool results, which make each step's history slower to read
- Long runs under sustained load
