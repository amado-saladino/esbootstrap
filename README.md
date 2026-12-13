# esbootstrap

Builds an Elasticsearch cluster on existing private EC2 instances (via SSM), behind an internal NLB.


## Create and Import Certificate

This step is required for Load Balancer

```sh
openssl req -x509 -newkey rsa:2048 -nodes \
  -keyout private-key.pem \
  -out certificate.pem \
  -days 365 \
  -subj "/CN=es-internal.my-domain.com" \
  -addext "subjectAltName=DNS:es-internal.my-domain.com,DNS:*.es-internal.my-domain.com"


aws acm import-certificate \
  --region us-east-1 \
  --certificate fileb://certificate.pem \
  --private-key fileb://private-key.pem
```

## SSM Access

Access EC2 instance privately without key, the instance must be assigned a role that allows ssm actions

```sh
aws ssm start-session --target i-0346ce7906e93f11c --region us-east-1
```

## Install

```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

Requires Python 3.10+ and AWS credentials with access to EC2, SSM, Resource Groups, ACM, ELBv2 and Parameter Store.

## Usage

```
python -m esbootstrap -c CONFIG.yml COMMAND
```

| Option | Description |
|---|---|
| `-c, --config PATH` | YAML config file (required, goes before the command) |
| `--help` | Show help |

| Command | Description |
|---|---|
| `preflight` | Run all checks; exit code 1 on any error, warnings do not fail |
| `bootstrap [--dry-run]` | Preflight, then all steps in order; resumable, never starts over. `--dry-run` only reports what would change |
| `health [--via auto\|nlb\|ssm] [--url URL] [--insecure]` | Cluster health. Exit code 0 green, 1 yellow, 2 red, 3 unreachable |
| `status [--via ...] [--url URL] [--insecure]` | Node table (roles, master, heap, version) and nodes in the state file but missing from the cluster (exit 2) |

`--via auto` (default) tries the NLB first and falls back to SSM on the leader if the NLB is not reachable from where you run the CLI. `--via nlb` / `--via ssm` force one. `--url` overrides the NLB URL (default `https://<NLB DNS name>`, use it when the ACM certificate is for your own domain); `--insecure` skips NLB certificate verification. Both commands need the elastic password (see below).

Bootstrap steps, in order: `nlb`, `node_sg`, `hosts`, `leader`, `install`, `certs`, `configure`, `cluster`.

Logs go to `<log_dir>/<command>-YYYYmmdd-HHMMSS.log` and are echoed to the screen. State is kept in `<state_dir>/<nlb name>.state.json` (leader, steps, resources); delete it only to deliberately start over.

## Config

See `config.example.yml`. All keys are required unless marked optional.

| Key | Description |
|---|---|
| `region`, `vpc_id` | AWS region and VPC of the instances |
| `resource_group_name` | AWS Resource Group holding the EC2 instances |
| `nlb.name`, `nlb.subnet_ids` | Internal NLB name and its subnets (warns if two share an AZ) |
| `target_group_prefix` | Prefix for the target group name |
| `acm_arn` | ACM certificate for the NLB TLS listener |
| `parameter_store_prefix` | Parameter Store path for CA and node keys/certs |
| `hostname_prefix` | Node hostnames become `<prefix>-1`, `<prefix>-2`, ... |
| `elasticsearch.version` | e.g. `9.1.0`; checked against elastic.co in preflight |
| `elasticsearch.package_format` | `debian` or `rpm`, downloaded from elastic.co |
| `elasticsearch.ca_path` | Where the CA file is placed on each node |
| `elasticsearch.cluster_name` | Optional; defaults to `hostname_prefix` |
| `tags` | List of `{Key, Value}` applied to all created resources |
| `state_dir`, `log_dir` | Optional; default `.esbootstrap`, `logs` |

## Instance requirements

**Discovery fallback:** if the resource group cannot be read (e.g. an SCP denies `resource-groups:ListGroupResources`, as in some sandboxes), preflight warns and uses every non-terminated instance in `vpc_id` that has a `Role` tag, and lists their IDs so you can confirm they are the cluster nodes. Preflight fails only if the group cannot be read **and** the instances cannot be listed by tag (or none are found). A group that is readable but empty is still an error.

Instances must be in the resource group (or, in the fallback, in `vpc_id`), running, in `vpc_id`, SSM-online, and carry a `Role` tag:

| Role | Meaning |
|---|---|
| `master` | Master-eligible, no data |
| `data` | Data only |
| `master-data` | Master-eligible and holds data |

At least one `master` or `master-data` node is required. Warning if two or more instances share an AZ.

## NLB step

Find-or-create by name, so reruns are safe. Security group `<nlb.name>-sg`: ingress 443 from the VPC CIDR; no other egress than 9200 to the nodes' security groups. Once the NLB SG exists, each node security group gets an ingress rule for 9200 from the NLB SG (and the NLB SG an egress rule to it). Listener is TLS :443 (ACM cert) forwarding to a TLS target group on :9200 (nodes serve HTTPS). A listener that forwards elsewhere is reported as drift and stops the run.

## Remote execution

Nodes are driven by SSM Run Command (`esbootstrap/nodes/remote.py`), which runs scripts as root (ssm-user is only used by Session Manager and has sudo).

## Hosts step

Hostnames are `<hostname_prefix>-N`, assigned once (sorted by instance id) and saved in the state file; they are never renumbered, new instances get the next number. Every node's `/etc/hosts` gets a block between `# BEGIN/END esbootstrap managed block` markers listing all nodes. Only that block is ever changed: default entries are untouched, the file is replaced atomically with owner/mode kept, the machine hostname is set to the same name (persistently, cloud-init told to preserve it), a one-time backup is saved as `/etc/hosts.esbootstrap.bak`, and the step refuses to edit if the markers are unbalanced.

## Install step

A leader is picked once at random among `master`/`master-data` nodes and saved in the state file. Each node downloads the `.deb`/`.rpm` for its architecture from `artifacts.elastic.co` (nodes need outbound internet, e.g. via NAT), verifies it against Elastic's `.sha512`, and installs it without starting the service. Nodes run in parallel. Same version already installed: skipped. A different version installed: the run fails rather than up/downgrading.

### elastic password (required to manage the cluster)

The package generates the `elastic` superuser password during install. The program saves the **leader's** password to `<state_dir>/<nlb name>.elastic-password` (mode 600) and never writes it to the log. **Keep this file: it is required to manage the cluster.** Passwords from the other nodes are discarded. If the leader was already installed before the file existed, the password must be reset with `elasticsearch-reset-password`.

`health`, `status` and the final `bootstrap` check read the password from, in order:

| Source | Meaning |
|---|---|
| `ESBOOTSTRAP_PASSWORD` | the password itself |
| `ESBOOTSTRAP_PASSWORD_FILE` | path of a file holding the password |
| `<state_dir>/<nlb name>.elastic-password` | default file written by the install step |

## Certificates step

No passwords on any key or certificate. The leader creates the CA once with `elasticsearch-certutil` and stores it as one SecureString (`<parameter_store_prefix>/ca`, PKCS#12, free tier). Every node gets the CA at `elasticsearch.ca_path` and generates its own certificate from it in `/etc/elasticsearch/certs/<hostname>.p12`, valid 10 years, with the hostname as the only name (no IPs). An existing node certificate is kept if it matches the hostname and is signed by the CA, otherwise regenerated. Each node's key and certificate are stored as PEM at `<parameter_store_prefix>/nodes/<hostname>/key` and `/cert`. The CA and keys are sent to nodes inside SSM commands, so SSM command history contains them: restrict access to it.

## Configure and cluster steps

Each node gets `/etc/elasticsearch/elasticsearch.yml` (original saved once as `.esbootstrap.bak`) with its hostname as `node.name`, `node.roles` from the `Role` tag, `discovery.seed_hosts` = all master-eligible hostnames, and security plus TLS on transport (CA certificate verification, since node certificates omit IP SANs) and HTTP using the node certificate. Only the leader gets `cluster.initial_master_nodes`, and only until the cluster has formed. The package's auto-config keystore passwords are removed (our certificates have none); the `elastic` password hash is kept. A config change on an already running node is never applied by restarting: you get a warning.

Then the leader is started, then the other nodes, which join through it. The step ends when the cluster is green with all nodes.

**Node security groups (`node_sg` step):** every node security group must accept TCP 9300 (transport) from every node security group, itself included. Preflight reports this (warning when a rule is missing, since bootstrap adds it); the step adds only the missing rules and logs the ones that already exist. Rules are SG-to-SG, never CIDR.

## Tests

```
.venv/bin/pip install -r requirements-dev.txt && .venv/bin/python -m pytest tests
```

Uses moto and simulated nodes; nothing touches a real AWS account. `tests/test_e2e.py` runs the whole step pipeline end to end, including rerun and resume-after-failure.

### Cluster Health

From inside any instance in the same VPC as Network Load Balancer, run these commands:

```sh
curl -u '<USERNAME>:<PASSWORD>' -k https://<NLB-DNS>/_cluster/health?pretty

curl -u '<USERNAME>:<PASSWORD>' -k https://<NLB-DNS>/_cat/nodes?v
```

## Notes

- No passwords are used for any key or certificate; the CA is a single passwordless PKCS#12 stored as one SecureString (must stay under the 4 KB free-tier limit).
- Certificates use hostnames only, never IPs.
