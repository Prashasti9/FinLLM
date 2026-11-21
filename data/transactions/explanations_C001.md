## C001 (risk score 9)

FLAGGED TRANSACTIONS (system data)
- T04405 | 2026-08-14 18:58 | transfer | $10,583.30 | to X1764 | CY | LARGE_VS_HISTORY; NEW_RECIPIENT_LARGE; FOREIGN_DESTINATION; ML_ANOMALY

WHY IT IS UNUSUAL (computed by the system)
- 1 of 1 flagged transactions were at least 10x the usual amount of $201.95 (highest: 52.4x).
- 1 of 1 went to a recipient this customer had never paid before.
- 1 of 1 were sent outside the US (CY).
- 1 of 1 were rated statistically unusual by the anomaly model.

POLICY REFERENCES (system data)
- Activity inconsistent with expected activity: FFIEC Suspicious Activity Reporting.pdf, page 8,7
- Automated identification of unusual activity: FFIEC Suspicious Activity Reporting.pdf, page 6,7
- Funds transfer monitoring: FFIEC Suspicious Activity Reporting.pdf, page 7
- Legitimate reasons for unusual activity: FFIEC Suspicious Activity Reporting.pdf, page 12
- SAR filing deadline: FFIEC Suspicious Activity Reporting.pdf, page 12
- SAR filing thresholds: FFIEC Suspicious Activity Reporting.pdf, page 1
- Transfers involving foreign or higher-risk locations: FFIEC Suspicious Activity Reporting.pdf, page 7

ANALYST NARRATIVE (AI-drafted, verify before use)
SUMMARY: A single transaction (T04405) occurred on 2026-08-14 18:58, transferring $10,583.30 to a recipient in CY, which is 52.4x the customer’s usual transaction amount, to a new recipient, and outside the US. The model identified it as statistically unusual.

OPEN QUESTIONS FOR THE ANALYST:
- What is the relationship or context behind the transfer to recipient X1764 in CY?
- Why was this transaction initiated at 18:58, a time outside the customer’s usual activity pattern?
- How does the recipient in CY relate to the customer’s known contacts or transaction history?

Decision: requires analyst review.

Checks: passed
