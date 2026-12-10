# Recipes for common console pages

Demo address `https://console.example.com/`; names come from the page's own accessible names.

## A settings form with sections

```bash
rbrowser drive s goto https://console.example.com/app/settings
rbrowser drive s aria main
rbrowser drive s type "Display name" "Acme Notes"
rbrowser drive s select "Default language" "English (United States)"
rbrowser drive s check checkbox "Email me about reviews"
rbrowser drive s clickin "Contact details" "Save"
rbrowser drive s waitfor "Saved"
```

## A table: read, then act on one row

```bash
RB_N=3000 rbrowser drive s aria "table"
rbrowser drive s click "Edit" --nth 2
```

Read the table first: the row you want is the one whose neighbouring cell says so; `--nth` counts from 0 in page order.

## A page that needs scrolling to reveal a button

```bash
rbrowser drive s run - <<'SNIPPET'
await page.getByRole('button', { name: 'Submit for review' }).scrollIntoViewIfNeeded();
return 'scrolled';
SNIPPET
```

## Waiting for a long save

```bash
rbrowser drive s click "Save"
rbrowser drive s waitfor "All changes saved"
```

## Collect a list into a file for the report

```bash
rbrowser drive s run - <<'SNIPPET'
const rows = await page.getByRole('row').allInnerTexts();
return rows.slice(0, 30).join('\n');
SNIPPET
```

Keep the output small; write what you need to a file in the work directory (`/w/<name>` inside the driver) and read
it from `rbrowser path <session>` on the host.
