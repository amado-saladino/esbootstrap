#!/usr/bin/env bash
set -euo pipefail

# --- Configuration ---
REGION="us-east-1"
AMI_ID="ami-00be561c77abfcb70"
INSTANCE_TYPE="t3.medium"
INSTANCE_PROFILE="EC2SSM"
SECURITY_GROUP_ID="sg-0e6d415bd29631a2a"
SUBNETS=("subnet-0234ab8f6409f7814" "subnet-04cf984f70e94e9fe" "subnet-048fe4eb94b5f33b8")
TOTAL_INSTANCES=3
# ---------------------

SUBNET_COUNT=${#SUBNETS[@]}

for ((i = 0; i < TOTAL_INSTANCES; i++)); do
  SUBNET_ID="${SUBNETS[$((i % SUBNET_COUNT))]}"
  INSTANCE_NAME="node-$((i + 1))"

  NETWORK_SPEC=$(cat <<EOF
[
  {
    "SubnetId": "${SUBNET_ID}",
    "AssociatePublicIpAddress": true,
    "DeviceIndex": 0,
    "Groups": ["${SECURITY_GROUP_ID}"]
  }
]
EOF
)

  TAG_SPEC=$(cat <<EOF
[
  {
    "ResourceType": "instance",
    "Tags": [
      {"Key": "Name", "Value": "${INSTANCE_NAME}"},
      {"Key": "Environment", "Value": "dev"},
      {"Key": "Owner", "Value": "platform-team"},
      {"Key": "ManagedBy", "Value": "ssm-script"},
      {"Key": "Role", "Value": "master-data"}
    ]
  }
]
EOF
)

  echo "Launching ${INSTANCE_NAME} in ${SUBNET_ID}..."

  INSTANCE_ID=$(aws ec2 run-instances \
    --region "${REGION}" \
    --image-id "${AMI_ID}" \
    --instance-type "${INSTANCE_TYPE}" \
    --ebs-optimized \
    --network-interfaces "${NETWORK_SPEC}" \
    --credit-specification '{"CpuCredits":"unlimited"}' \
    --tag-specifications "${TAG_SPEC}" \
    --iam-instance-profile "Name=${INSTANCE_PROFILE}" \
    --metadata-options '{"HttpEndpoint":"enabled","HttpPutResponseHopLimit":2,"HttpTokens":"required"}' \
    --private-dns-name-options '{"HostnameType":"ip-name","EnableResourceNameDnsARecord":false,"EnableResourceNameDnsAAAARecord":false}' \
    --count '1' \
    --query 'Instances[0].InstanceId' \
    --output text)

  echo " -> Launched ${INSTANCE_ID}"
done

