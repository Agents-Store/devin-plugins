# Cloud console audit (read only)

Task: «list the three biggest line items of last month's bill in the cloud console; change nothing».

```bash
rbrowser start --name billing-audit --allowed-mail person@example.com --url https://console.example.com/billing --lang en-US
rbrowser link billing-audit --password
```

The person opens the address, enters `person@example.com`, then the code that arrives there, then the screen login, then signs in to the console. The agent checks and reads one region, capped:

```bash
rbrowser drive billing-audit tabs
RB_N=3000 rbrowser drive billing-audit aria "table"
```

```
- table "Charges, last month":
  - row "Compute 1,240.00 USD"
  - row "Storage 310.50 USD"
  - row "Network 95.20 USD"
```

The agent reports the three lines with their amounts and the page address, and:

- touched nothing (only `aria`, `text`, `shot`);
- did not open the account's payment methods, API keys or members pages, which are outside the task;
- stops the session now:

```bash
rbrowser stop billing-audit
```

If the page shows a banner such as «Add a payment method» or «Upgrade your plan», the agent does not click it: it
mentions it to the person.
