| Field (unified path) | New section | Phase | Was asked in |
|---|---|---|---|
| contact.name / email / phone | 11 Practice identity | identity | Cred (About you) |
| business.legal_name | 11 Practice identity | identity | Cred + RCM (dup) |
| business.entity_type | 11 Practice identity | identity | Cred |
| business.dba_yn / dba_name + DBA proof | 11 Practice identity | identity | Cred |
| business.specialty | 11 Practice identity | identity | Cred + RCM (dup) |
| business.npi_status / type2_npi + matched-record selector | 11 Practice identity | identity | Cred + RCM (dup) |
| owners.count, owners.list.N.name / title / pct | 12 Owners & contacts | identity | Cred (Owners & officials) |
| signer.* | 12 Owners & contacts | identity | Cred |
| office_manager.* | 12 Owners & contacts | identity | Cred |
| billing_contacts.primary / secondary (RCM sold) | 12 Owners & contacts | identity | RCM (About your group) |
| practice.location_count | 13 Locations & addresses | identity | Cred + RCM (dup) |
| locations.N street / suite / city / state / ZIP / county | 13 Locations & addresses | identity | Cred + RCM (dup) |
| locations.N.name / phone | 13 Locations & addresses | identity | Cred |
| locations.N.group_npi (RCM sold) | 13 Locations & addresses | identity | RCM |
| practice.phone / fax / email / website | 13 Locations & addresses | identity | Cred |
| practice.mailing*, practice.remit* | 13 Locations & addresses | identity | Cred |
| uploads.address_file | 13 Locations & addresses | identity | Cred + RCM (dup) |
| location choice cards (page one) | 0 Welcome (page one) | identity | Pending CW confirm question |
| situation.ein_registered | 14 Tax ID & documents | identity | Cred |
| business.tin (encrypted) | 14 Tax ID & documents | identity | Cred + RCM (dup) |
| uploads.ein_letter, uploads.w9 | 14 Tax ID & documents | identity | Cred + RCM (dup) |
| consulting.focus / goals / challenges / timeline / stakeholders / notes | 21 Consulting goals | consulting | new |
| situation.kind / other / medicare / medicaid / california | 1 Your situation | credentialing | Cred |
| business.license*, opening_date, ehr, billing_agency | 2 Credentialing details | credentialing | Cred (ehr = RCM pm_emr, dup) |
| owners.list.N.dob / ssn / birth_* / home_* (encrypted where sensitive) | 3 Owner details | credentialing | Cred |
| practice.hours*, patient_limits, locations.N.landlord / lease_*, lease uploads | 4 Hours & proof of location | credentialing | Cred |
| coverage.*, banking.* (encrypted routing/account) | 5 Insurance & banking | credentialing | Cred |
| providers.list.N (shared roster: first/last/NPI/PTAN + credentialing details, Jotform parity) | 6 Providers | credentialing | Cred + RCM (dup name/NPI/PTAN) |
| payers.* | 7 Insurance plans (payers) | credentialing | Cred |
| rcm.group.group_type / pps_credentialing (asked only when Credentialing is not sold) | 31 Billing setup | rcm | RCM |
| rcm.group.go_live_date / treats_medicare / billing_npi_mode / bills_facility_charges / medicare_group_ptan | 31 Billing setup | rcm | RCM |
| rcm.systems.* (EHR question shared with Credentialing) | 32 Systems access | rcm | RCM |
| rcm.billing.* | 33 Billing processes | rcm | RCM |
| rcm.payers.* | 34 Payers for billing | rcm | RCM |

Duplicates merged: 21

| Question | Unified field | Old RCM field |
|---|---|---|
| Legal business name | business.legal_name | group.legal_name |
| Practice specialty | business.specialty | group.specialty |
| Group (Type 2) NPI | business.type2_npi | group.type2_npi |
| TIN / EIN (encrypted) | business.tin | group.tin |
| Number of locations | practice.location_count | group.location_count |
| Location street | locations.N.street1 | locations.N.street1 |
| Location suite | locations.N.street2 | locations.N.street2 |
| Location city | locations.N.city | locations.N.city |
| Location state | locations.N.state | locations.N.state |
| Location ZIP | locations.N.zip | locations.N.zip |
| Location county | locations.N.county | locations.N.county |
| Provider name | providers.list.N.first/last | providers.list.N.name |
| Provider NPI | providers.list.N.npi | providers.list.N.npi |
| Provider Medicare PTAN | providers.list.N.medicare_ptan | providers.list.N.ptan |
| Signed W-9 upload | uploads.w9 | uploads.w9 |
| IRS EIN letter upload | uploads.ein_letter | uploads.ein_letter |
| Location list upload (many locations) | uploads.address_file | uploads.address_file |
| Provider roster upload | uploads.provider_roster | uploads.provider_roster |
| EHR / practice-management system | business.ehr | systems.pm_emr |
| Is CHS/PPS doing your credentialing? (derived when Credentialing is sold) | products sold | group.pps_credentialing |
| Group type: new / established (derived from 'Your situation' when Credentialing is sold) | situation.kind | group.group_type |
