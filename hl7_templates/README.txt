HL7 Template Files
==================
Each .hl7 file in this folder is loaded automatically by the tool at startup.
You can add, edit or delete files here without changing any code.

FILE FORMAT
-----------
Lines starting with # are metadata or comments and are ignored when sending.

Two special metadata lines are recognised:
  # name: <display name shown in the dropdown>
  # description: <tooltip/help text>

All other lines are the HL7 message body. Use carriage returns (CR, \r) as
segment separators — the tool handles this automatically; just write one
segment per line in your text editor.

PLACEHOLDER SUBSTITUTION
------------------------
Use {placeholder} syntax anywhere in the message body. The tool replaces
these with the values from the fields when the message is sent.
Messages saved from the "Send HL7" tab use the same format. They are stored
in the hl7_templates folder of the data directory, not in this one.

Standard placeholders (always available):
  {ts}              Current timestamp  (YYYYMMDDHHmmss)
  {msgid}           Unique message control ID
  {pid}             Patient ID
  {name}            Patient name  (LAST^FIRST)
  {name_last}       Family name part only
  {name_first}      Given name part only
  {dob}             Date of birth  (YYYYMMDD)
  {sex}             Sex  (M / F / U)
  {acc}             Accession number
  {proc_code}       Procedure code
  {proc_desc}       Procedure description
  {modality}        Modality  (CT, MR, DX, XA, ...)
  {study_uid}       Study Instance UID  (leave blank if not known)
  {sending_app}     MSH-3  Sending application
  {sending_fac}     MSH-4  Sending facility
  {recv_app}        MSH-5  Receiving application
  {recv_fac}        MSH-6  Receiving facility
  {assigning_auth}  PID-3 assigning authority  (e.g. HOSP)

{accession}, {patient_id}, {patient_name}, {birth_date}, {timestamp} and
{control_id} are accepted as well. Any other name, such as {ward}, becomes an
extra field on the Send HL7 tab.

EXAMPLE - adding your own template
-----------------------------------
Create a new file, e.g.:  MyCustomMessage.hl7

  # name: ZXX^Z01 - My Custom Message
  # description: Internal workflow notification for our RIS integration.
  MSH|^~\&|{sending_app}|{sending_fac}|RIS|HOSP|{ts}||ZXX^Z01|{msgid}|P|2.3
  PID|1||{pid}^^^HOSP^MR||{name}||{dob}|{sex}
  ZXX|{acc}|CUSTOM_FIELD|{proc_desc}

Save the file, restart the tool (or click Refresh Templates), and it will
appear in the dropdown.
