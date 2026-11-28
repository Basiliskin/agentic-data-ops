#!/usr/bin/env bash
# Creates and deletes the one throwaway AWS machine for the DuckDB Server trial.
# Not a supported provisioning tool; not shipped in the adops package.
set -euo pipefail

AWS_PROFILE="${AWS_PROFILE:-adops-trial}"
AWS_REGION="${AWS_REGION:-eu-north-1}"
export AWS_PROFILE AWS_REGION AWS_PAGER=""

NAME="adops-trial"
TAG_FILTER="Name=tag:Project,Values=${NAME}"
TAGS="Tags=[{Key=Project,Value=${NAME}},{Key=Name,Value=${NAME}}]"
INSTANCE_TYPE="m7i-flex.large"
VCPU_QUOTA_CODE="L-1216C47A"
UBUNTU_AMI_PARAMETER="/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
BUDGET_LIMIT_USD="15"
KEY_PATH="${TRIAL_KEY_PATH:-$HOME/.ssh/${NAME}.pem}"
LIVE_STATES="pending,running,shutting-down,stopping,stopped"

USER_DATA=$(cat <<'EOF'
#!/bin/bash
set -euxo pipefail
shutdown -h +4320
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y docker.io docker-compose-v2 docker-buildx git
usermod -aG docker ubuntu
systemctl enable --now docker
EOF
)

die() {
  echo "trial-ec2: $*" >&2
  exit 1
}

usage() {
  echo "usage: scripts/trial-ec2.sh up|down" >&2
  echo "  up    create the ${NAME} machine (${INSTANCE_TYPE}, ${AWS_REGION})" >&2
  echo "  down  delete every ${NAME} resource: tagged Project=${NAME} or named ${NAME}" >&2
  exit 2
}

words() {
  tr -s '\t\n' '  ' | sed 's/^ *//; s/ *$//'
}

check_identity() {
  if ! ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text 2>/dev/null); then
    die "AWS credentials for profile ${AWS_PROFILE} are missing or expired. Run: aws login --profile ${AWS_PROFILE}"
  fi
}

check_vcpu_quota() {
  local quota whole
  quota=$(aws service-quotas get-service-quota --service-code ec2 \
    --quota-code "$VCPU_QUOTA_CODE" --query 'Quota.Value' --output text) \
    || die "could not read the On-Demand standard vCPU quota (${VCPU_QUOTA_CODE})"
  whole="${quota%%.*}"
  [[ "$whole" =~ ^[0-9]+$ ]] || die "unexpected vCPU quota value: ${quota}"
  if (( whole < 2 )); then
    die "On-Demand standard vCPU quota is ${quota}; ${INSTANCE_TYPE} needs 2. Not trying another type."
  fi
}

check_free_tier() {
  local eligible
  eligible=$(aws ec2 describe-instance-types --filters Name=free-tier-eligible,Values=true \
    --query 'InstanceTypes[].InstanceType' --output text | words) \
    || die "could not list free-tier eligible instance types in ${AWS_REGION}"
  case " ${eligible} " in
    *" ${INSTANCE_TYPE} "*) ;;
    *) die "${INSTANCE_TYPE} is not free-tier eligible in ${AWS_REGION}. Not trying another type." ;;
  esac
}

tagged_instances() {
  aws ec2 describe-instances --filters "$TAG_FILTER" "Name=instance-state-name,Values=${LIVE_STATES}" \
    --query 'Reservations[].Instances[].InstanceId' --output text | words
}

tagged_volumes() {
  local states="${1:-creating,available,in-use,deleting,error}"
  aws ec2 describe-volumes --filters "$TAG_FILTER" "Name=status,Values=${states}" \
    --query 'Volumes[].VolumeId' --output text | words
}

wait_for_volumes_to_settle() {
  local tries=0
  while [[ -n "$(tagged_volumes in-use,deleting)" ]] && (( tries < 24 )); do
    sleep 5
    tries=$((tries + 1))
  done
}

tagged_security_groups() {
  aws ec2 describe-security-groups --filters "$TAG_FILTER" \
    --query 'SecurityGroups[].GroupId' --output text | words
}

tagged_key_pairs() {
  aws ec2 describe-key-pairs --filters "$TAG_FILTER" --query 'KeyPairs[].KeyPairId' --output text | words
}

named_key_pairs() {
  aws ec2 describe-key-pairs --filters "Name=key-name,Values=${NAME}" \
    --query 'KeyPairs[].KeyPairId' --output text | words
}

named_security_groups() {
  aws ec2 describe-security-groups --filters "Name=group-name,Values=${NAME}" \
    --query 'SecurityGroups[].GroupId' --output text | words
}

union() {
  printf '%s\n' "$@" | sort -u | words
}

related_security_groups() {
  local tagged named
  tagged=$(tagged_security_groups)
  named=$(named_security_groups)
  union $tagged $named
}

related_key_pairs() {
  local tagged named
  tagged=$(tagged_key_pairs)
  named=$(named_key_pairs)
  union $tagged $named
}

budget_exists() {
  local out code
  if out=$(aws budgets describe-budget --region us-east-1 --account-id "$ACCOUNT_ID" \
    --budget-name "$NAME" --query Budget.BudgetName --output text 2>&1); then
    return 0
  fi
  [[ "$out" == *NotFoundException* ]] && return 1
  code=$(sed -n 's/.*(\([A-Za-z]*\)).*/\1/p' <<<"$out" | head -n 1)
  die "could not check the ${NAME} Budget (${code:-unknown error})"
}

refuse_leftovers() {
  local instances keys groups
  instances=$(tagged_instances)
  keys=$(related_key_pairs)
  groups=$(related_security_groups)
  if [[ -n "${instances}${keys}${groups}" ]]; then
    die "a previous ${NAME} machine, key pair or security group still exists. Run: scripts/trial-ec2.sh down"
  fi
  [[ ! -e "$KEY_PATH" ]] || die "${KEY_PATH} is left from a previous run. Run: scripts/trial-ec2.sh down"
}

ask_for_budget() {
  local answer="" email=""
  BUDGET_EMAIL=""
  if budget_exists; then
    echo "Budget ${NAME} already exists; leaving it as is."
    return
  fi
  read -r -p "Create an AWS Budget alert '${NAME}' at \$${BUDGET_LIMIT_USD} of usage? [y/N] " answer || answer=""
  [[ "$answer" =~ ^[Yy] ]] || return 0
  read -r -p "Alert email: " email || email=""
  [[ "$email" == ?*@?*.?* ]] || die "that does not look like an email address; no resources were created"
  BUDGET_EMAIL="$email"
}

create_budget() {
  [[ -n "$BUDGET_EMAIL" ]] || return 0
  # IncludeCredit=false: on the Free plan credits cover the bill, so a net-cost budget never fires.
  aws budgets create-budget --region us-east-1 --account-id "$ACCOUNT_ID" \
    --budget "{\"BudgetName\":\"${NAME}\",\"BudgetType\":\"COST\",\"TimeUnit\":\"MONTHLY\",\"BudgetLimit\":{\"Amount\":\"${BUDGET_LIMIT_USD}\",\"Unit\":\"USD\"},\"CostTypes\":{\"IncludeCredit\":false}}" \
    --notifications-with-subscribers "[{\"Notification\":{\"NotificationType\":\"ACTUAL\",\"ComparisonOperator\":\"GREATER_THAN\",\"Threshold\":100,\"ThresholdType\":\"PERCENTAGE\"},\"Subscribers\":[{\"SubscriptionType\":\"EMAIL\",\"Address\":\"${BUDGET_EMAIL}\"}]}]"
  BUDGET_EMAIL=""
  echo "Created Budget ${NAME} (\$${BUDGET_LIMIT_USD} alert)."
}

create_key_pair() {
  mkdir -p "$(dirname "$KEY_PATH")"
  chmod 700 "$(dirname "$KEY_PATH")"
  if ! (umask 077 && aws ec2 create-key-pair --key-name "$NAME" --key-type ed25519 \
    --tag-specifications "ResourceType=key-pair,${TAGS}" \
    --query KeyMaterial --output text >"$KEY_PATH"); then
    rm -f "$KEY_PATH"
    die "could not create the key pair"
  fi
  chmod 600 "$KEY_PATH"
}

create_security_group() {
  local vpc ip sg
  vpc=$(aws ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[].VpcId' --output text | words)
  [[ -n "$vpc" ]] || die "no default VPC in ${AWS_REGION}"
  ip=$(curl -fsS https://checkip.amazonaws.com | tr -d '[:space:]') || die "could not look up your public IP"
  [[ "$ip" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || die "unexpected public IP lookup result"
  sg=$(aws ec2 create-security-group --group-name "$NAME" --vpc-id "$vpc" \
    --description "adops DuckDB Server trial: SSH from one IP" \
    --tag-specifications "ResourceType=security-group,${TAGS}" \
    --query GroupId --output text)
  aws ec2 authorize-security-group-ingress --group-id "$sg" \
    --ip-permissions "IpProtocol=tcp,FromPort=22,ToPort=22,IpRanges=[{CidrIp=${ip}/32,Description=trial-ssh}]" \
    >/dev/null
  SECURITY_GROUP_ID="$sg"
}

latest_ubuntu_ami() {
  local ami
  ami=$(aws ssm get-parameter --name "$UBUNTU_AMI_PARAMETER" --query Parameter.Value --output text) \
    || die "could not read the Canonical Ubuntu 24.04 image parameter in ${AWS_REGION}"
  aws ec2 describe-images --image-ids "$ami" --query 'Images[0].[ImageId,RootDeviceName]' --output text
}

launch_instance() {
  local ami root id host
  read -r ami root <<<"$(latest_ubuntu_ami)"
  [[ "$ami" == ami-* ]] || die "could not find the Canonical Ubuntu 24.04 image in ${AWS_REGION}"
  id=$(aws ec2 run-instances --image-id "$ami" --instance-type "$INSTANCE_TYPE" \
    --key-name "$NAME" --security-group-ids "$SECURITY_GROUP_ID" \
    --block-device-mappings "DeviceName=${root},Ebs={VolumeSize=20,VolumeType=gp3,DeleteOnTermination=true}" \
    --instance-initiated-shutdown-behavior stop \
    --metadata-options HttpTokens=required \
    --user-data "$USER_DATA" \
    --tag-specifications "ResourceType=instance,${TAGS}" "ResourceType=volume,${TAGS}" \
    --query 'Instances[0].InstanceId' --output text)
  echo "Waiting for ${id} to start..."
  aws ec2 wait instance-running --instance-ids "$id"
  host=$(aws ec2 describe-instances --instance-ids "$id" \
    --query 'Reservations[0].Instances[0].PublicDnsName' --output text)
  if [[ -z "$host" || "$host" == None ]]; then
    host=$(aws ec2 describe-instances --instance-ids "$id" \
      --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
  fi
  echo
  echo "Machine ${id} is running. It shuts itself down 72 hours from boot."
  echo "Docker and git are still installing; on the machine, 'cloud-init status --wait' waits for them."
  echo "  ssh -i ${KEY_PATH} ubuntu@${host}"
  echo "Delete everything with: scripts/trial-ec2.sh down"
}

cmd_up() {
  check_identity
  check_vcpu_quota
  check_free_tier
  refuse_leftovers
  ask_for_budget
  create_budget
  create_key_pair
  create_security_group
  launch_instance
}

delete_each() {
  local what="$1" ids="$2" id
  shift 2
  for id in $ids; do
    echo "Deleting ${what} ${id}"
    "$@" "$id" >/dev/null
  done
}

delete_security_group() {
  local id="$1" tries=0 out
  until out=$(aws ec2 delete-security-group --group-id "$id" 2>&1); do
    [[ "$out" == *DependencyViolation* ]] || die "could not delete security group ${id}: ${out}"
    (( tries < 12 )) || die "security group ${id} is still in use after 2 minutes. Run down again."
    tries=$((tries + 1))
    sleep 10
  done
}

report_leftovers() {
  local instances volumes groups keys budget=""
  instances=$(tagged_instances)
  volumes=$(tagged_volumes)
  groups=$(related_security_groups)
  keys=$(related_key_pairs)
  if budget_exists; then budget="$NAME"; fi
  if [[ -z "${instances}${volumes}${groups}${keys}${budget}" && ! -e "$KEY_PATH" ]]; then
    echo "No ${NAME} resources are left."
    return 0
  fi
  echo "Still present:" >&2
  [[ -z "$instances" ]] || echo "  instances: ${instances}" >&2
  [[ -z "$volumes" ]] || echo "  volumes: ${volumes}" >&2
  [[ -z "$groups" ]] || echo "  security groups: ${groups}" >&2
  [[ -z "$keys" ]] || echo "  key pairs: ${keys}" >&2
  [[ -z "$budget" ]] || echo "  budget: ${budget}" >&2
  [[ ! -e "$KEY_PATH" ]] || echo "  local key: ${KEY_PATH}" >&2
  return 1
}

cmd_down() {
  local instances
  check_identity
  instances=$(tagged_instances)
  if [[ -n "$instances" ]]; then
    echo "Terminating ${instances}"
    aws ec2 terminate-instances --instance-ids $instances >/dev/null
    aws ec2 wait instance-terminated --instance-ids $instances
    wait_for_volumes_to_settle
  fi
  delete_each volume "$(tagged_volumes available)" aws ec2 delete-volume --volume-id
  delete_each "security group" "$(related_security_groups)" delete_security_group
  delete_each "key pair" "$(related_key_pairs)" aws ec2 delete-key-pair --key-pair-id
  rm -f "$KEY_PATH"
  if budget_exists; then
    echo "Deleting Budget ${NAME}"
    aws budgets delete-budget --region us-east-1 --account-id "$ACCOUNT_ID" --budget-name "$NAME"
  fi
  report_leftovers
}

case "${1:-}" in
  up) cmd_up ;;
  down) cmd_down ;;
  *) usage ;;
esac
