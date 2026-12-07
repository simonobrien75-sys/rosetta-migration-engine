"""Builds servicechecks.json / hosttemplates.json (Opsview REST API shape) for the synthetic corpus.

Every check carries a pre-registered expectation ("_expected") written BEFORE the tool was run:
  converted | converted-needs-review | do-not-migrate | manual
and optionally "_expected_thresholds" ([level, condition, value-in-Dynatrace-units]).
Keys starting with "_" are ignored by dtmigrate; they are not part of the Opsview API.
Run: python build_corpus.py   (stdlib only; deterministic)
"""
import json
from pathlib import Path

C, R, D, M = "converted", "converted-needs-review", "do-not-migrate", "manual"
LX, LP, WIN, NET = "OS - Linux Base", "OS - Linux Processes", "OS - Windows Base (NSClient)", "Network - SNMP Device"
WEB, SSL, SVC, MY = "Web - HTTP Services", "Web - Certificates and Content", "Network Services", "DB - MySQL"
PG, ORA, OPS, BIZ = "DB - PostgreSQL", "DB - Oracle", "Opsview - Component Monitoring", "Application - Business Scripts"
TRAP, STOR, VAR = "SNMP - Traps and Passive", "Storage - SNMP Appliance", "OS - Linux Threshold Variants"

PROVENANCE = {
    LX: "Modelled on the Monitoring Plugins check_load/check_disk/check_swap/check_users/check_ntp_time option syntax and the check names of Opsview's published 'OS - Unix Base' style Opspacks.",
    VAR: "Synthetic: exercises every Nagios threshold range form (N, N:, ~:N, N:M, @N:M), %-vs-absolute, units and per-host macros, using check_cpu/check_mem/check_disk/check_load syntax.",
    LP: "Monitoring Plugins check_procs syntax (-C command, -s state, -w/-c ranges); names follow Opsview's process-monitoring Opspack conventions.",
    WIN: "NSClient++ check_nt variables (CPULOAD, MEMUSE, USEDDISKSPACE, SERVICESTATE, PROCSTATE, UPTIME) as documented by NSClient++; check_nrpe counter checks follow the NSClient++ CheckCounter syntax.",
    NET: "SNMP polling checks in Opsview's service-check shape (oid / comparison / value fields) using standard MIB-II and widely documented vendor OIDs; check_icmp/check_ping per Monitoring Plugins.",
    WEB: "Monitoring Plugins check_http/check_tcp documented options; names follow Opsview's web Opspack conventions.",
    SSL: "check_http -S/-C certificate-expiry and -s content-match options from the Monitoring Plugins documentation.",
    SVC: "Monitoring Plugins check_dns/check_smtp/check_ssh/check_ftp/check_imap/check_ldap/check_ntp documented options.",
    MY: "Monitoring Plugins check_mysql and the community check_mysql_health plugin option syntax.",
    PG: "Monitoring Plugins check_pgsql and community check_postgres option syntax.",
    ORA: "Community check_oracle_health syntax plus invented in-house wrapper scripts (typical of Oracle estates).",
    OPS: "Names follow Opsview's own component-monitoring Opspack ('Opsview Agent', 'Opsview Master' style); plugin names are illustrative.",
    BIZ: "Invented in-house business-logic scripts, representative of the long tail every estate has. No Dynatrace equivalent exists without extensions.",
    TRAP: "Passive and SNMP-trap service checks in Opsview's checktype shape; trap names are standard MIB-II traps.",
    STOR: "SNMP polling of generic storage-appliance style OIDs (illustrative; no vendor data).",
}

CH = []   # (name, plugin, args, templates, expected, why, extra, expected_thresholds)


def A(name, plugin, args, tmpls, exp, why, ev=None, **extra):
    CH.append((name, plugin, args, tmpls if isinstance(tmpls, list) else [tmpls], exp, why, extra, ev))


def SNMP(name, oid, tmpls, why, wv="", cv="", cmp_=">", **extra):
    A(name, None, "", tmpls, M, why, checktype={"name": "SNMP Polling"}, oid=oid, warning_value=wv,
      critical_value=cv, warning_comparison=cmp_, critical_comparison=cmp_, **extra)


def PASSIVE(name, tmpls, why, trap=False):
    A(name, None, "", tmpls, M, why, checktype={"name": "SNMP Trap" if trap else "Passive"})


def W(w, c):
    return [["warning", w[0], w[1]], ["critical", c[0], c[1]]]


MB = 1048576


def LOADEV(a, b):
    return [["warning", "ABOVE", x] for x in a] + [["critical", "ABOVE", x] for x in b]


# ---- OS - Linux Base
A("Load Average", "check_load", "-w 5,4,3 -c 10,8,6", LX, C, "load triplet -> three detectors", LOADEV([5, 4, 3], [10, 8, 6]))
A("Load Average (small host)", "check_load", "-w 1.5,1.2,1.0 -c 3.0,2.5,2.0", LX, C, "float triplet", LOADEV([1.5, 1.2, 1.0], [3.0, 2.5, 2.0]))
A("Load Average (per CPU)", "check_load", "-r -w 0.7,0.6,0.5 -c 1.5,1.2,1.0", LX, R, "-r normalises by CPU count; unit differs from host load")
A("Disk: /", "check_disk", "-w 20% -c 10% -p /", LX, C, "free % thresholds", W(("BELOW", 20), ("BELOW", 10)))
A("Disk: /var", "check_disk", "-w 15% -c 8% -p /var", LX, C, "free % thresholds", W(("BELOW", 15), ("BELOW", 8)))
A("Disk: /home", "check_disk", "-w 25% -c 12% -p /home", LX, C, "free % thresholds", W(("BELOW", 25), ("BELOW", 12)))
A("Disk: /var/log (MB)", "check_disk", "-w 2048 -c 1024 -p /var/log", LX, C, "absolute MB free", W(("BELOW", 2048 * MB), ("BELOW", 1024 * MB)))
A("Disk: /backup (5G suffix)", "check_disk", "-w 5G -c 2G -p /backup", LX, C, "size suffix G", W(("BELOW", 5 * 1024 * MB), ("BELOW", 2 * 1024 * MB)))
A("Disk: /archive (units GB)", "check_disk", "-w 100 -c 50 -u GB -p /archive", LX, C, "-u GB changes threshold unit", W(("BELOW", 100 * 1024 * MB), ("BELOW", 50 * 1024 * MB)))
A("Disk: / and /var (two partitions)", "check_disk", "-w 10% -c 5% -p / -p /var", LX, C, "repeated -p: one detector per mount point",
  W(("BELOW", 10), ("BELOW", 5)) + W(("BELOW", 10), ("BELOW", 5)))
A("Disk: all filesystems", "check_disk", "-w 15% -c 7% -A -x /dev/shm", LX, R, "no single mount point; all filesystems")
A("Disk inodes: /data", "check_disk", "-W 10% -K 5% -p /data", LX, M, "inode thresholds (-W/-K); no inode metric mapped")
A("Disk: /srv (host macros)", "check_disk", "-w %DISK_WARNING% -c %DISK_CRITICAL% -p /srv", [LX, VAR], M, "per-host macro thresholds; no value to migrate")
A("Memory", "check_mem", "-u -w 85 -c 95", LX, C, "used %", W(("ABOVE", 85), ("ABOVE", 95)))
A("Memory (free)", "check_mem", "-f -w 15 -c 5", LX, C, "free % inverted to used %", W(("ABOVE", 85), ("ABOVE", 95)))
A("Memory (macros)", "check_mem", "-u -w %MEM_WARN% -c %MEM_CRIT%", [LX, VAR], M, "per-host macro thresholds")
A("Swap", "check_swap", "-w 50% -c 25%", LX, R, "free % needs swap total to convert")
A("CPU", "check_cpu", "-w 80 -c 95", LX, C, "plain percent", W(("ABOVE", 80), ("ABOVE", 95)))
A("CPU iowait", "check_cpu_stats", "-w 20 -c 40 -t iowait", LX, M, "iowait has no mapped metric")
A("Zombie processes", "check_procs", "-w 5 -c 10 -s Z", LX, M, "no zombie-process metric")
A("Total processes", "check_procs", "-w 250 -c 400", LX, M, "no host process-count metric verified")
A("Uptime", "check_uptime", "", LX, D, "host restart/availability events are built in")
A("Logged-in users", "check_users", "-w 5 -c 10", LX, M, "no equivalent")
A("NTP offset", "check_ntp_time", "-H pool.ntp.org -w 0.5 -c 1", LX, M, "no equivalent")
A("Backup stamp age", "check_file_age", "-f /var/run/backup.stamp -w 90000 -c 180000", LX, M, "file age; custom")
A("Syslog errors", "check_log", "-F /var/log/messages -O /tmp/messages.old -q ERROR", LX, M, "log pattern; use Dynatrace log ingest, not a metric alert")
A("Host Alive", "check_icmp", "-H $HOSTADDRESS$", LX, D, "host availability is built in where OneAgent is installed")
A("Auto-restart agent", "check_procs", "-C nrpe -c 1:", LX, M, "has an event handler (remediation) which needs a Dynatrace Workflow", event_handler="restart_nrpe.sh")
A("Disk: /tmp (auto cleanup)", "check_disk", "-w 20% -c 10% -p /tmp", LX, M, "event handler runs a clean-up script; needs a Workflow", event_handler="clean_tmp.sh")
A("Load (event handler)", "check_load", "-w 8,6,4 -c 16,12,8", LX, M, "event handler present; remediation is not migrated", event_handler="dump_top.sh")

# ---- OS - Linux Threshold Variants (range syntax)
A("CPU (~:N form)", "check_cpu", "-w ~:80 -c ~:95", VAR, C, "~:N means alert above N", W(("ABOVE", 80), ("ABOVE", 95)))
A("CPU (0:N form)", "check_cpu", "-w 0:80 -c 0:95", VAR, C, "0:N is equivalent to N", W(("ABOVE", 80), ("ABOVE", 95)))
A("CPU (two-sided)", "check_cpu", "-w 10:90 -c 5:95", VAR, R, "alerts outside 10..90: needs a second detector for the low side", W(("ABOVE", 90), ("ABOVE", 95)))
A("Memory (inside range)", "check_mem", "-u -w @80:100 -c @95:100", VAR, R, "@ range: alert inside 80..100, i.e. above 80", W(("ABOVE", 80), ("ABOVE", 95)))
A("Memory (free, N: form)", "check_mem", "-f -w 15: -c 5:", VAR, C, "N: means alert below N", W(("ABOVE", 85), ("ABOVE", 95)))
A("Load (single value)", "check_load", "-w 5 -c 10", VAR, R, "single value for a load triplet; period ambiguous")
A("CPU (decimal)", "check_cpu", "-w 82.5 -c 96.25", VAR, C, "decimal thresholds", W(("ABOVE", 82.5), ("ABOVE", 96.25)))
A("Disk (no thresholds)", "check_disk", "-p /mnt/ro", VAR, M, "check with no thresholds")
A("Swap (garbled)", "check_swap", "-w fifty -c 25%", VAR, M, "unparseable warning threshold must not be dropped silently")
A("CPU (macro in range)", "check_cpu", "-w ~:%CPU_WARN% -c ~:%CPU_CRIT%", VAR, M, "macro inside a range")
A("Load (macro triplet)", "check_load", "-w %LOAD_W1%,%LOAD_W5%,%LOAD_W15% -c 10,8,6", VAR, M, "partially macro-driven triplet")

# ---- OS - Linux Processes
for svc in ("sshd", "crond", "chronyd", "rsyslogd"):
    A(f"Process: {svc}", "check_procs", f"-C {svc} -c 1:", LP, D, "process availability is built into OneAgent/Davis")
A("Process: httpd count", "check_procs", "-C httpd -w 5:200 -c 1:400", LP, M, "process count range; no verified metric")
A("Process: java heap proxy", "check_procs", "-C java -a 'Xmx4g' -w 1:3 -c 1:5", LP, M, "argument-matched process count")
A("Process: nrpe", "check_procs", "-C nrpe -c 1:", LP, D, "process availability is built in")

# ---- Windows (check_nt / NRPE)
A("Windows CPU Load", "check_nt", "-H $HOSTADDRESS$ -p 12489 -v CPULOAD -l 5,80,90", WIN, R, "5-minute average semantics", W(("ABOVE", 80), ("ABOVE", 90)))
A("Windows Memory Usage", "check_nt", "-H $HOSTADDRESS$ -p 12489 -v MEMUSE -w 80 -c 90", WIN, C, "used %", W(("ABOVE", 80), ("ABOVE", 90)))
A("Windows Drive C:", "check_nt", "-H $HOSTADDRESS$ -p 12489 -v USEDDISKSPACE -l C -w 80 -c 90", WIN, C, "used % -> free %", W(("BELOW", 20), ("BELOW", 10)))
A("Windows Drive D:", "check_nt", "-H $HOSTADDRESS$ -p 12489 -v USEDDISKSPACE -l D -w 85 -c 95", WIN, C, "used % -> free %", W(("BELOW", 15), ("BELOW", 5)))
A("Windows Uptime", "check_nt", "-H $HOSTADDRESS$ -p 12489 -v UPTIME", WIN, D, "host restart events are built in")
A("Windows Service: Spooler", "check_nt", "-H $HOSTADDRESS$ -p 12489 -v SERVICESTATE -d SHOWALL -l Spooler", WIN, D, "service availability is built in")
A("Windows Service: W3SVC", "check_nt", "-H $HOSTADDRESS$ -p 12489 -v SERVICESTATE -d SHOWALL -l W3SVC", WIN, D, "service availability is built in")
A("Windows Process: sqlservr.exe", "check_nt", "-H $HOSTADDRESS$ -p 12489 -v PROCSTATE -d SHOWALL -l sqlservr.exe", WIN, D, "process availability is built in")
A("Windows Pagefile", "check_nrpe", "-H $HOSTADDRESS$ -c CheckCounter -a \"Counter=\\Paging File(_Total)\\% Usage\" MaxWarn=50 MaxCrit=80", WIN, M, "NSClient counter syntax; no mapped metric")
A("Windows Event Log errors", "check_nrpe", "-H $HOSTADDRESS$ -c CheckEventLog -a file=application filter=\"generated gt -1h AND level eq error\" MaxWarn=1 MaxCrit=5", WIN, M, "event log; use Dynatrace log ingest")
A("Windows Updates pending", "check_nrpe", "-H $HOSTADDRESS$ -c check_wsus_pending -a 10 20", WIN, M, "custom PowerShell script")
A("NRPE responding", "check_nrpe", "-H $HOSTADDRESS$", WIN, D, "agent reachability is built in")

# ---- Network device (SNMP)
A("Network Ping", "check_ping", "-H $HOSTADDRESS$ -w 100.0,20% -c 500.0,60% -p 5", NET, R, "RTT/loss needs a Synthetic ICMP monitor")
A("Network Latency (icmp)", "check_icmp", "-H $HOSTADDRESS$ -w 200,20% -c 500,60% -n 3", NET, R, "RTT/loss needs a Synthetic ICMP monitor")
A("Host Alive (device)", "check_icmp", "-H $HOSTADDRESS$", NET, D, "default reachability check")
SNMP("Interface Gi0/1 status", ".1.3.6.1.2.1.2.2.1.8.1", NET, "ifOperStatus; SNMP extension needed", cv="1", cmp_="!=")
SNMP("Interface Gi0/1 in-octets rate", ".1.3.6.1.2.1.2.2.1.10.1", NET, "ifInOctets rate; SNMP extension needed", wv="80000000", cv="95000000", calculate_rate="1")
SNMP("Interface Gi0/1 out-octets rate", ".1.3.6.1.2.1.2.2.1.16.1", NET, "ifOutOctets rate", wv="80000000", cv="95000000", calculate_rate="1")
SNMP("Device CPU 5min", ".1.3.6.1.4.1.9.2.1.58.0", NET, "vendor CPU OID", wv="70", cv="90")
SNMP("Device memory used", ".1.3.6.1.4.1.9.9.48.1.1.1.5.1", NET, "vendor memory OID", wv="800000000", cv="900000000")
A("Device uptime", "check_snmp", "-H $HOSTADDRESS$ -C $SNMP_COMMUNITY$ -o .1.3.6.1.2.1.1.3.0 -w 100: -c 10:", NET, M, "sysUpTime via check_snmp")
A("Device temperature", "check_snmp", "-H $HOSTADDRESS$ -C $SNMP_COMMUNITY$ -o .1.3.6.1.4.1.9.9.13.1.3.1.3.1007 -w 55 -c 65", NET, M, "vendor OID")
A("Fan state", "check_snmp", "-H $HOSTADDRESS$ -C $SNMP_COMMUNITY$ -o .1.3.6.1.4.1.9.9.13.1.4.1.3.1006 -r 1", NET, M, "string/regex match on OID")
A("UPS battery status", "check_snmp", "-H $HOSTADDRESS$ -C $SNMP_COMMUNITY$ -o .1.3.6.1.2.1.33.1.2.1.0 -w 3 -c 4", NET, M, "UPS-MIB")

# ---- Storage
SNMP("Pool usage %", ".1.3.6.1.4.1.99999.1.2.1.0", STOR, "illustrative storage OID", wv="80", cv="90")
SNMP("Volume latency ms", ".1.3.6.1.4.1.99999.1.3.1.0", STOR, "illustrative storage OID", wv="20", cv="50")
SNMP("Disk failed count", ".1.3.6.1.4.1.99999.1.4.1.0", STOR, "illustrative storage OID", wv="1", cv="2")
SNMP("Controller state", ".1.3.6.1.4.1.99999.1.5.1.0", STOR, "enumerated state", cv="1", cmp_="!=")

# ---- Web
A("HTTP - shop frontend", "check_http", "-H shop.example.com -u /health -w 2 -c 5", WEB, R, "needs an HTTP monitor created first", W(("ABOVE", 2000), ("ABOVE", 5000)))
A("HTTP - API status", "check_http", "-H api.example.com -p 8080 -u /v1/status -e 200 -w 1 -c 3 -t 10", WEB, R, "needs an HTTP monitor", W(("ABOVE", 1000), ("ABOVE", 3000)))
A("HTTP - login page (fast)", "check_http", "-H login.example.com -w 0.5 -c 1.5", WEB, R, "sub-second thresholds in seconds", W(("ABOVE", 500), ("ABOVE", 1500)))
A("HTTP - redirect follow", "check_http", "-H www.example.com -f follow -w 3 -c 8", WEB, R, "follows redirects", W(("ABOVE", 3000), ("ABOVE", 8000)))
A("HTTP - host macro", "check_http", "-H $HOSTADDRESS$ -w $_HOSTRESP_W$ -c $_HOSTRESP_C$", WEB, M, "Nagios custom-variable thresholds")
A("TCP 443", "check_tcp", "-H $HOSTADDRESS$ -p 443 -w 1 -c 3", WEB, M, "no verified Grail synthetic TCP metric")
A("TCP 3306", "check_tcp", "-H $HOSTADDRESS$ -p 3306", [WEB, MY], M, "port listener, no thresholds")
A("Apache workers", "check_apache_status", "-H $HOSTADDRESS$ -w 100 -c 200", WEB, M, "mod_status busy workers; extension needed")
A("Tomcat heap", "check_jmx", "-U service:jmx:rmi:///jndi/rmi://$HOSTADDRESS$:9999/jmxrmi -O java.lang:type=Memory -A HeapMemoryUsage -K used -w 3000000000 -c 3500000000", WEB, M, "JMX; use the Dynatrace Java extension")
A("Nginx status", "check_nginx_status", "-H $HOSTADDRESS$ -w 500 -c 900", WEB, M, "stub_status")

# ---- Certificates and content
A("HTTPS cert expiry", "check_http", "-H www.example.com -S -C 30,14", SSL, M, "certificate days remaining; no static-threshold metric")
A("HTTPS cert expiry (api)", "check_http", "-H api.example.com -S -C 21,7", SSL, M, "certificate days remaining")
A("Content: welcome string", "check_http", "-H www.example.com -s Welcome", SSL, M, "content match; needs a synthetic assertion")
A("Content: no error banner", "check_http", "-H www.example.com -s 'Service unavailable' --invert-regex", SSL, M, "negative content match")
A("SSL cert (ssl_cert plugin)", "check_ssl_cert", "-H www.example.com -w 30 -c 14", SSL, M, "community plugin")

# ---- Network services
A("DNS lookup", "check_dns", "-H www.example.com -s ns1.example.com -w 1 -c 3", SVC, M, "needs a synthetic DNS monitor")
A("DNS lookup (ms form)", "check_dns", "-H www.example.com -s ns2.example.com -w 1500ms -c 3000ms", SVC, M, "millisecond suffix thresholds")
A("SMTP", "check_smtp", "-H mail.example.com -w 2 -c 5", SVC, M, "no equivalent")
A("SSH", "check_ssh", "-H $HOSTADDRESS$", SVC, M, "service banner")
A("FTP", "check_ftp", "-H ftp.example.com -w 2 -c 5", SVC, M, "no equivalent")
A("IMAP", "check_imap", "-H mail.example.com -p 993 -S", SVC, M, "no equivalent")
A("LDAP", "check_ldap", "-H ldap.example.com -b dc=example,dc=com -w 1 -c 3", SVC, M, "no equivalent")
A("NTP peer", "check_ntp_peer", "-H ntp1.example.com -w 0.5 -c 1", SVC, M, "no equivalent")

# ---- Databases
A("MySQL connection", "check_mysql", "-H $HOSTADDRESS$ -u monitor -p %MYSQL_PASSWORD%", MY, M, "connectivity; credential macro")
A("MySQL replication", "check_mysql", "-H $HOSTADDRESS$ -u monitor -p %MYSQL_PASSWORD% -S -w 5 -c 20", MY, M, "replica lag")
A("MySQL threads connected", "check_mysql_health", "--mode threads-connected --warning 80 --critical 95", MY, M, "extension needed")
A("MySQL slow queries", "check_mysql_health", "--mode slow-queries --warning 0.1 --critical 1", MY, M, "extension needed")
A("MySQL InnoDB buffer hit ratio", "check_mysql_health", "--mode innodb-bufferpool-hitrate --warning 99: --critical 95:", MY, M, "extension needed")
A("PostgreSQL connection", "check_pgsql", "-H $HOSTADDRESS$ -d postgres -w 2 -c 5", PG, M, "connectivity")
A("PostgreSQL connections", "check_postgres", "--action=backends -w 90% -c 95%", PG, M, "extension needed")
A("PostgreSQL replication lag", "check_postgres", "--action=hot_standby_delay -w 1048576 -c 10485760", PG, M, "extension needed")
A("PostgreSQL database size", "check_postgres", "--action=database_size -w 50GB -c 80GB", PG, M, "extension needed")
A("PostgreSQL locks", "check_postgres", "--action=locks -w 100 -c 200", PG, M, "extension needed")
A("Oracle tablespace USERS", "check_oracle_health", "--mode tablespace-usage --name USERS --warning 90 --critical 95", ORA, M, "extension needed")
A("Oracle ASM diskgroup", "check_oracle_health", "--mode asm-usage --warning 85 --critical 92", ORA, M, "extension needed")
A("Oracle buffer hit ratio", "check_oracle_health", "--mode sga-data-buffer-hit-ratio --warning 98: --critical 95:", ORA, M, "extension needed")
A("Oracle archive log space", "check_oracle_arch.sh", "-w 80 -c 90", ORA, M, "in-house wrapper script")
A("Oracle batch jobs failed", "check_oracle_jobs.pl", "-w 1 -c 3", ORA, M, "in-house script")

# ---- Opsview components
A("Opsview Agent", "check_nrpe", "-H $HOSTADDRESS$ -c check_opsview_agent", OPS, D, "agent reachability is built in")
A("Opsview Master load", "check_load", "-w 4,3,2 -c 8,6,4", OPS, C, "standard load on the master", LOADEV([4, 3, 2], [8, 6, 4]))
A("Opsview Result Queue", "check_opsview_results_queue", "-w 100 -c 500", OPS, M, "Opsview-specific")
A("Opsview Slave Status", "check_opsview_slave_status", "-w 1 -c 2", OPS, M, "Opsview-specific")
A("Opsview Rest API", "check_http", "-H $HOSTADDRESS$ -S -u /rest -w 3 -c 6", OPS, R, "HTTP RTT", W(("ABOVE", 3000), ("ABOVE", 6000)))

# ---- Business scripts
A("Order queue depth", "check_orders_queue", "-w 100 -c 500", BIZ, M, "business logic script")
A("Batch job freshness", "check_batch_age.py", "--warn 3600 --crit 7200", BIZ, M, "business logic script")
A("Payment gateway latency", "check_pay_gw.pl", "-w 1.5 -c 3", BIZ, M, "business logic script")
A("Report generation exit", "run_report_check.sh", "", BIZ, M, "exit-code only script")
A("ETL row count delta", "check_etl_rows", "-w 5% -c 15%", BIZ, M, "business logic script")

# ---- Passive / traps
PASSIVE("Nightly backup completed", TRAP, "passive, pushed by backup job")
PASSIVE("Cron heartbeat", TRAP, "passive heartbeat")
PASSIVE("linkDown trap", TRAP, "SNMP trap", trap=True)
PASSIVE("coldStart trap", TRAP, "SNMP trap", trap=True)
PASSIVE("authenticationFailure trap", TRAP, "SNMP trap", trap=True)


def build():
    checks, bytemplate = [], {}
    for i, (name, plugin, args, tmpls, exp, why, extra, ev) in enumerate(CH, 1):
        sc = {"id": i, "name": name, "plugin": {"name": plugin} if plugin else None, "args": args,
              "checktype": {"name": "Active Plugin"}, "check_attempts": 3, "check_interval": 300,
              "servicegroup": {"name": tmpls[0].split(" - ")[0]}, "check_period": {"name": "24x7"},
              "hosttemplates": [{"name": t} for t in tmpls], "event_handler": "", "description": "",
              "_expected": exp, "_why": why}
        sc.update(extra)
        if sc["plugin"] is None:
            sc.pop("plugin")
        if ev is not None:
            sc["_expected_thresholds"] = ev
        checks.append(sc)
        for t in tmpls:
            bytemplate.setdefault(t, []).append({"name": name})
    templates = [{"name": t, "description": PROVENANCE[t], "_provenance": PROVENANCE[t],
                  "servicechecks": bytemplate[t]} for t in PROVENANCE if t in bytemplate]
    assert len(checks) >= 80 and len(templates) >= 10, (len(checks), len(templates))
    here = Path(__file__).parent / "opsview"
    here.mkdir(exist_ok=True)
    for fn, rows in (("servicechecks.json", checks), ("hosttemplates.json", templates)):
        (here / fn).write_text(json.dumps({"list": rows, "summary": {"rows": len(rows), "allrows": len(rows), "totalpages": 1}},
                                          indent=1) + "\n", encoding="utf-8")
    return len(checks), len(templates)


if __name__ == "__main__":
    print("checks=%d templates=%d" % build())
