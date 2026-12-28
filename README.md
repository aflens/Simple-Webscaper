# Public employee directory scraper for Danish and English websites.

A lightweight web scraper designed to extract employee information from websites, including names, job titles, email addresses, phone numbers, and departments. The scraper supports data export in CSV, Excel, and JSON formats. Detailed installation and usage instructions can be found in the README file.
---

Windows quick start
======================================

1. Extract ZIP into a folder.
2. Open that folder in File Explorer, type cmd into the address bar and press Enter.
3. Install dependencies:
   py -m pip install requests beautifulsoup4 pandas openpyxl

4. Try A Danish example:
   py employee_scraper.py https://Example.dk/ --max-pages 200 --depth 5

5. Try an English website:
   py employee_scraper.py https://example.com/ --max-pages 200 --depth 5

      (Replace the example URL with a real public staff directory.)

Optional JavaScript support:
   py -m pip install playwright
   py -m playwright install chromium
   py employee_scraper.py https://example.org/team/ --javascript

Multiple sites:
   py employee_scraper.py https://site-one.dk https://site-two.com --output results

Results: employees.csv, employees.json and employees.xlsx (Excel).

HOW IT WORKS
- Searches staff/contact links in Danish and English.
- Extracts schema.org Person structured data, common staff cards, and custom
  contact tiles containing employee work-email links.
- Removes duplicates by work email where possible, preserves source URLs.
- Restricts crawling to the starting host, checks robots.txt, and rate limits.
- Does not bypass logins or other access restrictions.

LIMITATIONS
- No generic parser can guarantee all employees on every website.
- Directory layouts without mailto links, standard cards, or structured data
  may require a site-specific adapter.
- Review names, titles, and departments in the output before using it.
- Respect site terms and applicable personal-data requirements.
