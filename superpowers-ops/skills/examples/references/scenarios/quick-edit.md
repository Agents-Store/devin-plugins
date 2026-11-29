# Scenario: a quick edit

Project `demo-shop`. The user types `/superpowers-ops:quick rename the config key shipping_fee to delivery_fee in
config.ts and its one test`, or starts a message with «быстро: …».

1. **Check:** two files, no design choice, not risky, no deploy or settings. It is quick.
2. **First line:** «Быстрая правка: переименовываю ключ shipping_fee в delivery_fee в config.ts и тесте. Без TDD:
   переименование.» No question about TDD.
3. **Change and test:** rename, run only the config suite. A text-only edit (a README line) would get no test, just
   the one check.
4. **Commit by path:** `git add config.ts config.test.ts`, one commit `refactor(config): rename shipping_fee to
   delivery_fee`. No push.
5. **Report:** two lines, what changed and the commit.
6. **When it stops being quick:** the key turns out to be read in six more files and in the deploy settings. The agent
   says so in one line and switches to the normal process with a plan.
