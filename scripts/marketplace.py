#!/usr/bin/env python3
"""
AWS Marketplace Catalog API automation for version submission.

Commands:
  validate  - Check product exists and has required metadata
  submit    - Submit a new AMI version with CloudFormation template
  status    - Check submission status
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import boto3
import yaml

from cfn_template_check import TemplateError, check_template


CONFIG_FILE = "marketplace_config.yaml"
CHANGESET_FILE = ".marketplace_changeset"
CATALOG_REGION = "us-east-1"  # Catalog API only available in us-east-1


def load_config():
    """Load and validate marketplace config file."""
    config_path = Path(CONFIG_FILE)
    if not config_path.exists():
        print(f"Error: {CONFIG_FILE} not found")
        sys.exit(1)

    with open(config_path) as f:
        config = yaml.safe_load(f)

    return config


def get_catalog_client():
    """Get boto3 client for Marketplace Catalog API."""
    return boto3.client("marketplace-catalog", region_name=CATALOG_REGION)


def version_to_param_suffix(version: str) -> str:
    """Convert version string to parameter suffix (1.0.0 -> 100)."""
    return version.replace(".", "")


def get_ami_parameter_name(config: dict, version: str) -> str:
    """Get the expected AMI parameter name for a version."""
    pattern = config.get("ami_parameter_pattern", "AsgAmiIdv{version}")
    suffix = version_to_param_suffix(version)
    return pattern.format(version=suffix)


# -----------------------------------------------------------------------------
# Validate command
# -----------------------------------------------------------------------------

def cmd_validate(args):
    """Validate product exists and has required metadata."""
    config = load_config()

    product_id = config.get("product_id", "").strip()
    if not product_id:
        print("Error: product_id not set in marketplace_config.yaml")
        print("Create your product in the AWS Marketplace Management Portal first,")
        print("then copy the Product ID to the config file.")
        sys.exit(1)

    print(f"Validating product {product_id}...")
    print()

    client = get_catalog_client()

    try:
        response = client.describe_entity(
            Catalog="AWSMarketplace",
            EntityId=product_id
        )
    except client.exceptions.ResourceNotFoundException:
        print(f"Error: Product {product_id} not found")
        print("Check the product_id in marketplace_config.yaml")
        sys.exit(1)
    except Exception as e:
        print(f"Error describing product: {e}")
        sys.exit(1)

    # Parse the entity details
    details = json.loads(response.get("Details", "{}"))

    # Check required fields
    required_fields = {
        "Title": details.get("Description", {}).get("ProductTitle"),
        "Short description": details.get("Description", {}).get("ShortDescription"),
        "Long description": details.get("Description", {}).get("LongDescription"),
        "Logo URL": details.get("PromotionalResources", {}).get("LogoUrl"),
        "Highlights": details.get("Description", {}).get("Highlights", []),
        "Support description": details.get("SupportInformation", {}).get("Description"),
    }

    all_valid = True
    for field, value in required_fields.items():
        if field == "Highlights":
            if value and len(value) > 0:
                print(f"  ✓ {field}: {len(value)} highlight(s)")
            else:
                print(f"  ✗ {field}: missing (need at least 1)")
                all_valid = False
        elif value:
            display = value[:50] + "..." if len(str(value)) > 50 else value
            print(f"  ✓ {field}: {display}")
        else:
            print(f"  ✗ {field}: missing")
            all_valid = False

    print()
    if all_valid:
        print("Product is ready for version submission.")
        return 0
    else:
        print("Product is NOT ready for version submission.")
        print("Fill in missing fields in the AWS Marketplace Management Portal.")
        return 1


# -----------------------------------------------------------------------------
# Submit command
# -----------------------------------------------------------------------------

def parse_changelog(version: str) -> str:
    """Extract release notes for a version from CHANGELOG.md."""
    changelog_path = Path("CHANGELOG.md")
    if not changelog_path.exists():
        print("Error: CHANGELOG.md not found")
        sys.exit(1)

    content = changelog_path.read_text()

    # Look for # {version} section (single #, not ##)
    pattern = rf"^# {re.escape(version)}\s*$"
    match = re.search(pattern, content, re.MULTILINE)

    if not match:
        print(f"Error: Version {version} not found in CHANGELOG.md")
        print(f"Add a '# {version}' section with release notes.")
        sys.exit(1)

    # Extract content until next # {version} or end of file
    start = match.end()
    next_section = re.search(r"^# \d+\.", content[start:], re.MULTILINE)

    if next_section:
        end = start + next_section.start()
    else:
        end = len(content)

    release_notes = content[start:end].strip()

    if not release_notes:
        print(f"Error: Release notes for version {version} are empty")
        sys.exit(1)

    return release_notes


def validate_template_parameter(config: dict, version: str) -> bool:
    """Check that the versioned AMI parameter exists in the CloudFormation template."""
    param_name = get_ami_parameter_name(config, version)

    # Check if template already exists
    template_path = Path("dist/template.yaml")
    if not template_path.exists():
        print("Error: dist/template.yaml not found")
        print("Run 'make synth-to-file' before submitting.")
        sys.exit(1)

    try:
        template = check_template(template_path)
    except TemplateError as exc:
        print(f"Error: {template_path}: {exc}")
        print("Run 'make synth-to-file' before submitting.")
        sys.exit(1)

    parameters = template.get("Parameters") or {}
    if param_name not in parameters:
        print(f"Error: Parameter {param_name} not found in template")
        print(f"Add this parameter to your CDK stack for version {version}")
        print()
        print("Expected parameter names in template:")
        ami_params = [p for p in parameters.keys() if "Ami" in p]
        for p in ami_params[:5]:
            print(f"  - {p}")
        sys.exit(1)

    print(f"  ✓ Parameter {param_name} found in template")
    return True


def publish_template(version: str, ami_param_name: str) -> str:
    """Publish template to S3 and return the URL.

    publish-template.sh re-synthesizes the template and uploads nothing
    unless the new output is a valid CloudFormation template that still
    declares ami_param_name. If the template is already published and
    byte-identical (the usual case: it is published with the dev profile,
    which owns the artifacts bucket, and submitted with the prod profile,
    which cannot write to it), the published copy is used as is.
    """
    print("Publishing template to S3...")

    result = subprocess.run(
        ["bash", "/scripts/publish-template.sh", version],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "REQUIRE_PARAMETERS": ami_param_name,
            "SKIP_IF_PUBLISHED": "1",
        },
    )

    if result.returncode != 0:
        print(f"Error: Failed to publish template")
        print(result.stderr)
        print(
            "If this is an S3 AccessDenied under the prod profile, publish the "
            "template first with the dev profile (make publish "
            "TEMPLATE_VERSION=<version>) so the submit can reuse it."
        )
        sys.exit(1)

    # Extract URL from output
    for line in result.stdout.split("\n"):
        line = line.strip()
        for prefix, label in (
            ("Copied to ", "Published to"),
            ("Already published, unchanged: ", "Using already-published template"),
        ):
            if line.startswith(prefix) and line.endswith("template.yaml"):
                url = line[len(prefix):]
                print(f"  ✓ {label} {url}")
                return url

    # publish-template.sh always prints the URL after a successful upload.
    # Guessing one here could point the submission at a template that was
    # never uploaded.
    print("Error: publish-template.sh did not report the template URL")
    print(result.stdout)
    sys.exit(1)


def cmd_submit(args):
    """Submit a new AMI version to AWS Marketplace."""
    config = load_config()

    # Validate required config
    product_id = config.get("product_id", "").strip()
    if not product_id:
        print("Error: product_id not set in marketplace_config.yaml")
        sys.exit(1)

    ami_access_role_arn = config.get("ami_access_role_arn", "").strip()
    if not ami_access_role_arn:
        print("Error: ami_access_role_arn not set in marketplace_config.yaml")
        sys.exit(1)

    print("Validating configuration...")
    print(f"  ✓ Product ID: {product_id}")
    print(f"  ✓ AMI access role ARN configured")
    print()

    # Validate template parameter exists
    print("Validating CloudFormation template...")
    validate_template_parameter(config, args.version)
    print()

    # Publish template
    template_url = publish_template(args.version, get_ami_parameter_name(config, args.version))
    print()

    # Parse release notes
    print("Parsing release notes from CHANGELOG.md...")
    release_notes = parse_changelog(args.version)
    print(f"  ✓ Found release notes for version {args.version}")
    print()

    # Build the AddDeliveryOptions request
    ami_param_name = get_ami_parameter_name(config, args.version)

    delivery_options = []

    # Only add standalone AMI delivery option if explicitly enabled
    if config.get("include_standalone_ami", False):
        delivery_options.append({
            "Details": {
                "AmiDeliveryOptionDetails": {
                    "AmiSource": {
                        "AmiId": args.ami_id,
                        "AccessRoleArn": ami_access_role_arn,
                        "UserName": config.get("username", "ubuntu"),
                        "OperatingSystemName": config.get("operating_system", "UBUNTU"),
                        "OperatingSystemVersion": config.get("operating_system_version", "24.04"),
                    },
                    "UsageInstructions": config.get("usage_instructions", "See documentation for usage instructions."),
                    "RecommendedInstanceType": config.get("recommended_instance_type", "t3.medium"),
                    "SecurityGroups": config.get("security_groups", [
                        {
                            "IpProtocol": "tcp",
                            "FromPort": 443,
                            "ToPort": 443,
                            "IpRanges": ["0.0.0.0/0"]
                        }
                    ])
                }
            }
        })

    # Add CloudFormation delivery option
    cfn_delivery_option = {
        "DeliveryOptionTitle": f"CloudFormation Template v{args.version}",
        "Details": {
            "DeploymentTemplateDeliveryOptionDetails": {
                "Template": template_url,
                "UsageInstructions": config.get("usage_instructions", "See documentation for usage instructions."),
                "RecommendedInstanceType": config.get("recommended_instance_type", "t3.medium"),
                "TemplateSources": [
                    {
                        "ParameterName": ami_param_name,
                        "AmiSource": {
                            "AmiId": args.ami_id,
                            "AccessRoleArn": ami_access_role_arn,
                            "UserName": config.get("username", "ubuntu"),
                            "OperatingSystemName": config.get("operating_system", "UBUNTU"),
                            "OperatingSystemVersion": config.get("operating_system_version", "24.04"),
                        }
                    }
                ]
            }
        }
    }

    # Add required fields from delivery_option config section
    delivery_option_config = config.get("delivery_option", {})

    short_desc = delivery_option_config.get("short_description", "").strip()
    if not short_desc:
        print("Error: delivery_option.short_description is required in marketplace_config.yaml")
        sys.exit(1)
    cfn_delivery_option["Details"]["DeploymentTemplateDeliveryOptionDetails"]["ShortDescription"] = short_desc

    long_desc = delivery_option_config.get("long_description", "").strip()
    if not long_desc:
        print("Error: delivery_option.long_description is required in marketplace_config.yaml")
        sys.exit(1)
    cfn_delivery_option["Details"]["DeploymentTemplateDeliveryOptionDetails"]["LongDescription"] = long_desc

    arch_diagram_url = delivery_option_config.get("architecture_diagram_url", "").strip()
    if not arch_diagram_url:
        print("Error: delivery_option.architecture_diagram_url is required in marketplace_config.yaml")
        sys.exit(1)
    cfn_delivery_option["Details"]["DeploymentTemplateDeliveryOptionDetails"]["ArchitectureDiagram"] = arch_diagram_url

    delivery_options.append(cfn_delivery_option)

    details_document = {
        "Version": {
            "VersionTitle": args.version,
            "ReleaseNotes": release_notes
        },
        "DeliveryOptions": delivery_options
    }

    change_set = [
        {
            "ChangeType": "AddDeliveryOptions",
            "Entity": {
                "Type": "AmiProduct@1.0",
                "Identifier": product_id
            },
            "DetailsDocument": details_document
        }
    ]

    print("Submitting version to AWS Marketplace...")

    client = get_catalog_client()

    try:
        response = client.start_change_set(
            Catalog="AWSMarketplace",
            ChangeSet=change_set
        )
    except Exception as e:
        print(f"Error submitting change set: {e}")
        sys.exit(1)

    changeset_id = response.get("ChangeSetId")
    changeset_arn = response.get("ChangeSetArn")

    print(f"  ✓ Change set created: {changeset_id}")
    print()

    # Save changeset ID for status command
    with open(CHANGESET_FILE, "w") as f:
        json.dump({
            "changeset_id": changeset_id,
            "changeset_arn": changeset_arn,
            "version": args.version,
            "ami_id": args.ami_id
        }, f, indent=2)

    print(f"Change set ID saved to {CHANGESET_FILE}")
    print("Check status with: make marketplace-status")
    print()
    print("Note: Version submission can take a few hours to complete.")

    return 0


# -----------------------------------------------------------------------------
# Status command
# -----------------------------------------------------------------------------

def cmd_status(args):
    """Check submission status."""
    changeset_id = args.changeset_id

    # Try to load from file if not provided
    if not changeset_id:
        changeset_path = Path(CHANGESET_FILE)
        if not changeset_path.exists():
            print(f"Error: No changeset ID provided and {CHANGESET_FILE} not found")
            print("Run 'make marketplace-submit' first, or provide CHANGESET_ID=xxx")
            sys.exit(1)

        with open(changeset_path) as f:
            data = json.load(f)
            changeset_id = data.get("changeset_id")

    print(f"Change set: {changeset_id}")

    client = get_catalog_client()

    try:
        response = client.describe_change_set(
            Catalog="AWSMarketplace",
            ChangeSetId=changeset_id
        )
    except Exception as e:
        print(f"Error describing change set: {e}")
        sys.exit(1)

    status = response.get("Status")
    start_time = response.get("StartTime")
    end_time = response.get("EndTime")

    print(f"Status: {status}")
    if start_time:
        print(f"Started: {start_time}")
    if end_time:
        print(f"Ended: {end_time}")

    print()

    if status == "SUCCEEDED":
        print("Version submission succeeded!")
        return 0
    elif status == "FAILED":
        print("Version submission failed.")
        print()
        # Show error details
        change_set = response.get("ChangeSet", [])
        for change in change_set:
            error_details = change.get("ErrorDetailList", [])
            for error in error_details:
                print(f"Error: {error.get('ErrorCode')}")
                print(f"Message: {error.get('ErrorMessage')}")
        return 1
    elif status == "CANCELLED":
        print("Version submission was cancelled.")
        return 1
    else:
        print("Version submission is in progress. This can take a few hours.")
        return 0


# -----------------------------------------------------------------------------
# Main
# -----------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="AWS Marketplace Catalog API automation"
    )
    subparsers = parser.add_subparsers(dest="command", help="Commands")

    # validate command
    validate_parser = subparsers.add_parser(
        "validate",
        help="Check product exists and has required metadata"
    )
    validate_parser.set_defaults(func=cmd_validate)

    # submit command
    submit_parser = subparsers.add_parser(
        "submit",
        help="Submit a new AMI version"
    )
    submit_parser.add_argument(
        "--ami-id",
        required=True,
        help="AMI ID to submit"
    )
    submit_parser.add_argument(
        "--version",
        required=True,
        help="Version string (e.g., 1.0.0)"
    )
    submit_parser.set_defaults(func=cmd_submit)

    # status command
    status_parser = subparsers.add_parser(
        "status",
        help="Check submission status"
    )
    status_parser.add_argument(
        "--changeset-id",
        help="Change set ID (reads from .marketplace_changeset if not provided)"
    )
    status_parser.set_defaults(func=cmd_status)

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(1)

    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
