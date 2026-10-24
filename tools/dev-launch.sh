#!/bin/bash
# Phase 1検証用: SlotのRunnerを手動で起動する。discord Lambdaができたら置き換える
# 使い方:
#   tools/dev-launch.sh <slot>              SGを同期してSpotインスタンスを起動する
#   tools/dev-launch.sh --delete-sg <slot>  SG spot-play-<slot> を削除する
set -euo pipefail

cd "$(dirname "$0")/.."
tf_out() { terraform -chdir=terraform output -raw "$1"; }

delete_sg=false
if [[ "${1:-}" == "--delete-sg" ]]; then
  delete_sg=true
  shift
fi
slot=${1:?usage: dev-launch.sh [--delete-sg] <slot>}

export AWS_REGION
AWS_REGION=$(tf_out region)
bucket=$(tf_out bucket)
vpc_id=$(aws ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[0].VpcId' --output text)
sg_name="spot-play-$slot"
sg_id=$(aws ec2 describe-security-groups \
  --filters "Name=group-name,Values=$sg_name" "Name=vpc-id,Values=$vpc_id" \
  --query 'SecurityGroups[0].GroupId' --output text)

if $delete_sg; then
  [[ "$sg_id" == "None" ]] || aws ec2 delete-security-group --group-id "$sg_id"
  exit 0
fi

slot_json=$(aws s3 cp "s3://$bucket/slots/$slot/slot.json" -)
# slot.jsonを s として式を評価する
field() { python3 -c 'import json, sys; s = json.load(sys.stdin); print(eval(sys.argv[1]))' "$1" <<< "$slot_json"; }

if [[ "$sg_id" == "None" ]]; then
  sg_id=$(aws ec2 create-security-group --group-name "$sg_name" --vpc-id "$vpc_id" \
    --description "spot-play slot $slot" \
    --tag-specifications "ResourceType=security-group,Tags=[{Key=ManagedBy,Value=spot-play},{Key=Slot,Value=$slot}]" \
    --query GroupId --output text)
fi
# ポートはslot.jsonの宣言に揃える（既存ルールは置き換える）
current=$(aws ec2 describe-security-groups --group-ids "$sg_id" --query 'SecurityGroups[0].IpPermissions' --output json)
[[ "$current" == "[]" ]] || aws ec2 revoke-security-group-ingress --group-id "$sg_id" --ip-permissions "$current" > /dev/null
permissions=$(field "json.dumps([{'IpProtocol': p['proto'], 'FromPort': p['from'], 'ToPort': p['to'], 'IpRanges': [{'CidrIp': '0.0.0.0/0'}]} for p in s['ports']])")
aws ec2 authorize-security-group-ingress --group-id "$sg_id" --ip-permissions "$permissions" > /dev/null

dns=$(field "s['dns']")
disk_gb=$(field "s.get('disk_gb', 30)")
first_type=$(field "s['instance_types'][0]")
arch=$(aws ec2 describe-instance-types --instance-types "$first_type" \
  --query 'InstanceTypes[0].ProcessorInfo.SupportedArchitectures[0]' --output text)

instance_id=""
for type in $(field "' '.join(s['instance_types'])"); do
  echo "trying $type (spot)" >&2
  if instance_id=$(aws ec2 run-instances \
    --launch-template "LaunchTemplateId=$(tf_out launch_template_id),Version=\$Default" \
    --instance-type "$type" \
    --image-id "resolve:ssm:/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-$arch" \
    --security-group-ids "$sg_id" \
    --instance-market-options 'MarketType=spot,SpotOptions={SpotInstanceType=one-time,InstanceInterruptionBehavior=terminate}' \
    --block-device-mappings "DeviceName=/dev/xvda,Ebs={VolumeSize=$disk_gb,VolumeType=gp3,Encrypted=true,DeleteOnTermination=true}" \
    --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=spot-play-$slot},{Key=ManagedBy,Value=spot-play},{Key=Slot,Value=$slot},{Key=DnsName,Value=$dns},{Key=DnsTtl,Value=60}]" \
    --query 'Instances[0].InstanceId' --output text); then
    break
  fi
  instance_id=""
done
[[ -n "$instance_id" ]] || { echo "failed to launch" >&2; exit 1; }

aws ec2 wait instance-running --instance-ids "$instance_id"
ip=$(aws ec2 describe-instances --instance-ids "$instance_id" \
  --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
echo "instance_id=$instance_id public_ip=$ip"
