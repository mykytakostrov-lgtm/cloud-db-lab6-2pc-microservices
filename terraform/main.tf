# main.tf - Автоматичне розгортання інфраструктури ЛР6 у регіоні us-east-1
terraform {
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 5.0" }
  }
}

provider "aws" {
  region = "us-east-1"
}

variable "db_password" {
  type      = string
  sensitive = true
}

variable "admin_ip_cidrs" {
  type    = list(string)
  default = ["0.0.0.0/0"]
}

variable "s3_bucket_name" {
  type    = string
  default = "kostrov-ks32-lab6-receipts-2026"
}

locals {
  svc_dir = fileexists("${path.module}/shop_service.py") ? path.module : "${path.module}/../services"
}

data "aws_vpc" "default" {
  default = true
}

# 1. Security Groups (Магазин, Склад, Банк, RDS)
resource "aws_security_group" "shop_sg" {
  name   = "lab6-shop-sg"
  vpc_id = data.aws_vpc.default.id
  ingress {
    from_port   = 8080
    to_port     = 8080
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
  ingress {
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = var.admin_ip_cidrs
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "warehouse_sg" {
  name   = "lab6-warehouse-sg"
  vpc_id = data.aws_vpc.default.id
  ingress {
    from_port       = 8081
    to_port         = 8081
    protocol        = "tcp"
    security_groups = [aws_security_group.shop_sg.id]
  }
  ingress {
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = var.admin_ip_cidrs
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "bank_sg" {
  name   = "lab6-bank-sg"
  vpc_id = data.aws_vpc.default.id
  ingress {
    from_port       = 8082
    to_port         = 8082
    protocol        = "tcp"
    security_groups = [aws_security_group.shop_sg.id]
  }
  ingress {
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = var.admin_ip_cidrs
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_security_group" "rds_sg" {
  name   = "lab6-rds-sg"
  vpc_id = data.aws_vpc.default.id
  ingress {
    from_port       = 3306
    to_port         = 3306
    protocol        = "tcp"
    security_groups = [aws_security_group.shop_sg.id, aws_security_group.warehouse_sg.id, aws_security_group.bank_sg.id]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

# 2. Amazon S3 Bucket (створюється через AWS CLI через SCP-обмеження GetBucketObjectLockConfiguration у AWS Academy)
locals {
  s3_bucket_id = var.s3_bucket_name
}

# 3. Amazon RDS MySQL 8.0 (Single-AZ)
resource "aws_db_instance" "lab6_rds" {
  identifier             = "lab6-mysql-rds"
  engine                 = "mysql"
  engine_version         = "8.0"
  instance_class         = "db.t4g.micro"
  allocated_storage      = 20
  username               = "admin"
  password               = var.db_password
  vpc_security_group_ids = [aws_security_group.rds_sg.id]
  skip_final_snapshot    = true
  publicly_accessible    = false
}

# 4. Три інстанси EC2 (t3.micro, Amazon Linux 2023, LabInstanceProfile)
data "aws_ami" "al2023" {
  most_recent = true
  owners      = ["amazon"]
  filter {
    name   = "name"
    values = ["al2023-ami-2023.*-x86_64"]
  }
}

resource "aws_instance" "warehouse" {
  ami                    = data.aws_ami.al2023.id
  instance_type          = "t3.micro"
  iam_instance_profile   = "LabInstanceProfile"
  vpc_security_group_ids = [aws_security_group.warehouse_sg.id]
  key_name               = "vockey"
  tags                   = { Name = "Lab6-Warehouse" }

  user_data = <<-EOF
    #!/bin/bash
    set -e
    dnf install -y python3-pip
    pip3 install flask pymysql requests boto3 || python3 -m pip install flask pymysql requests boto3
    mkdir -p /opt/lab6
    echo '${base64gzip(file("${local.svc_dir}/warehouse_service.py"))}' | base64 -d | gunzip > /opt/lab6/warehouse_service.py
    cat > /opt/lab6/warehouse.env <<ENVEOF
    RDS_HOST=${aws_db_instance.lab6_rds.address}
    RDS_USER=admin
    RDS_PASS=${var.db_password}
    ENVEOF
    cat > /etc/systemd/system/warehouse.service <<SVCEOF
    [Unit]
    Description=Lab6 Warehouse Service
    After=network-online.target
    [Service]
    EnvironmentFile=/opt/lab6/warehouse.env
    ExecStart=/usr/bin/python3 /opt/lab6/warehouse_service.py
    Restart=always
    RestartSec=3
    [Install]
    WantedBy=multi-user.target
    SVCEOF
    systemctl daemon-reload
    systemctl enable --now warehouse
  EOF
}

resource "aws_instance" "bank" {
  ami                    = data.aws_ami.al2023.id
  instance_type          = "t3.micro"
  iam_instance_profile   = "LabInstanceProfile"
  vpc_security_group_ids = [aws_security_group.bank_sg.id]
  key_name               = "vockey"
  tags                   = { Name = "Lab6-Bank" }

  user_data = <<-EOF
    #!/bin/bash
    set -e
    dnf install -y python3-pip
    pip3 install flask pymysql requests boto3 || python3 -m pip install flask pymysql requests boto3
    mkdir -p /opt/lab6
    echo '${base64gzip(file("${local.svc_dir}/bank_service.py"))}' | base64 -d | gunzip > /opt/lab6/bank_service.py
    cat > /opt/lab6/bank.env <<ENVEOF
    RDS_HOST=${aws_db_instance.lab6_rds.address}
    RDS_USER=admin
    RDS_PASS=${var.db_password}
    ENVEOF
    cat > /etc/systemd/system/bank.service <<SVCEOF
    [Unit]
    Description=Lab6 Bank Service
    After=network-online.target
    [Service]
    EnvironmentFile=/opt/lab6/bank.env
    ExecStart=/usr/bin/python3 /opt/lab6/bank_service.py
    Restart=always
    RestartSec=3
    [Install]
    WantedBy=multi-user.target
    SVCEOF
    systemctl daemon-reload
    systemctl enable --now bank
  EOF
}

resource "aws_instance" "shop" {
  ami                    = data.aws_ami.al2023.id
  instance_type          = "t3.micro"
  iam_instance_profile   = "LabInstanceProfile"
  vpc_security_group_ids = [aws_security_group.shop_sg.id]
  key_name               = "vockey"
  tags                   = { Name = "Lab6-Shop-Coordinator" }

  user_data = <<-EOF
    #!/bin/bash
    set -e
    dnf install -y python3-pip mariadb105
    pip3 install flask pymysql requests boto3 || python3 -m pip install flask pymysql requests boto3
    mkdir -p /opt/lab6
    echo '${base64gzip(file("${local.svc_dir}/shop_service.py"))}' | base64 -d | gunzip > /opt/lab6/shop_service.py
    cat > /opt/lab6/shop.env <<ENVEOF
    RDS_HOST=${aws_db_instance.lab6_rds.address}
    RDS_USER=admin
    RDS_PASS=${var.db_password}
    WAREHOUSE_URL=http://${aws_instance.warehouse.private_ip}:8081
    BANK_URL=http://${aws_instance.bank.private_ip}:8082
    S3_BUCKET=${local.s3_bucket_id}
    AWS_REGION=us-east-1
    DECISION_DELAY=0
    ENVEOF
    cat > /opt/lab6/backup.sh <<'BKEOF'
    #!/bin/bash
    set -e
    set -a
    source /opt/lab6/shop.env
    set +a
    TS=$(date +%Y-%m-%d_%H-%M-%S)
    mysqldump -h "$RDS_HOST" -u "$RDS_USER" -p"$RDS_PASS" --databases shop warehouse bank > "/tmp/rds_backup_$TS.sql"
    aws s3 cp "/tmp/rds_backup_$TS.sql" "s3://$S3_BUCKET/backups/rds_backup_$TS.sql"
    rm -f "/tmp/rds_backup_$TS.sql"
    BKEOF
    chmod +x /opt/lab6/backup.sh
    cat > /etc/systemd/system/shop.service <<SVCEOF
    [Unit]
    Description=Lab6 Shop Coordinator Service
    After=network-online.target
    [Service]
    EnvironmentFile=/opt/lab6/shop.env
    ExecStart=/usr/bin/python3 /opt/lab6/shop_service.py
    Restart=always
    RestartSec=3
    [Install]
    WantedBy=multi-user.target
    SVCEOF
    systemctl daemon-reload
    systemctl enable --now shop
  EOF
}

output "shop_public_url" {
  value = "http://${aws_instance.shop.public_ip}:8080"
}

output "warehouse_public_ip" {
  value = aws_instance.warehouse.public_ip
}

output "bank_public_ip" {
  value = aws_instance.bank.public_ip
}

output "rds_endpoint" {
  value = aws_db_instance.lab6_rds.address
}

output "s3_bucket" {
  value = local.s3_bucket_id
}
