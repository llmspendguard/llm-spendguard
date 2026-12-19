# Receipt cells 2 measurement (incomplete)
35,000 raw-ledger projects, 31,466 snapshot projects; copied synthetic ledger, cProfile, warm cache; allocation refused for the project tallies because usage basis was unavailable.
Before: 10.430 s ([profile](RECEIPT_CELLS2_PROFILE_BEFORE.txt)); after instrumentation: 25.286 s ([top 15](RECEIPT_CELLS2_PROFILE_AFTER.txt)) under concurrent checks; an unprofiled build took 11.898 s. No snapshot build optimization has been demonstrated; these timings are not a speed comparison.
Raw-aggregate comparison: 35,001 projects, 0 mismatches, including 31,466 snapshot projects; it shares production tally assembly and the allocation-refusal fixture limits its coverage. Independent full-tally parity and a strict deadline proof remain unimplemented.
