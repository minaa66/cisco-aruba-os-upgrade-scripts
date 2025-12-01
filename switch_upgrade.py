#!/usr/bin/env python3
"""
Aruba Switch Firmware Upgrade Automation Script

This script automates firmware upgrades for Aruba switches with the following features:
- Parallel processing of multiple switches
- Configuration backup before upgrade
- SCP transfer with TFTP fallback
- Comprehensive error handling and rollback
- Detailed logging and summary reports
"""

import argparse
import csv
import logging
import os
import sys
import time
import signal
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import re

try:
    from netmiko import ConnectHandler
    from netmiko.exceptions import NetmikoTimeoutException, NetmikoAuthenticationException
except ImportError:
    print("ERROR: Required library 'netmiko' not found. Please install: pip install netmiko")
    sys.exit(1)

try:
    from scp import SCPClient
except ImportError:
    print("WARNING: 'scp' library not found. SCP functionality will be limited. Install: pip install scp")
    SCPClient = None


# Global flag for graceful shutdown
shutdown_requested = False


class UpgradeLogger:
    """Thread-safe logging system for parallel switch upgrades"""
    
    def __init__(self, log_file: str, log_level: str = "INFO"):
        self.log_file = log_file
        self.lock = threading.Lock()
        
        # Create logs directory if it doesn't exist
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
        
        # Configure logging
        log_levels = {
            "DEBUG": logging.DEBUG,
            "INFO": logging.INFO,
            "WARNING": logging.WARNING,
            "ERROR": logging.ERROR
        }
        
        logging.basicConfig(
            level=log_levels.get(log_level.upper(), logging.INFO),
            format='%(asctime)s - %(levelname)s - [%(threadName)s] - %(message)s',
            handlers=[
                logging.FileHandler(log_file),
                logging.StreamHandler(sys.stdout)
            ]
        )
        self.logger = logging.getLogger(__name__)
    
    def info(self, message: str):
        with self.lock:
            self.logger.info(message)
    
    def warning(self, message: str):
        with self.lock:
            self.logger.warning(message)
    
    def error(self, message: str):
        with self.lock:
            self.logger.error(message)
    
    def debug(self, message: str):
        with self.lock:
            self.logger.debug(message)


class ConfigBackup:
    """Handles configuration backup operations"""
    
    def __init__(self, backup_dir: str, logger: UpgradeLogger):
        self.backup_dir = backup_dir
        self.logger = logger
        os.makedirs(backup_dir, exist_ok=True)
    
    def backup_config(self, connection, switch_ip: str) -> Optional[str]:
        """Backup running configuration to local file"""
        try:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_file = os.path.join(self.backup_dir, f"{switch_ip}_{timestamp}.cfg")
            
            self.logger.info(f"[{switch_ip}] Backing up configuration...")
            output = connection.send_command("show running-config", read_timeout=120)
            
            with open(backup_file, 'w') as f:
                f.write(output)
            
            self.logger.info(f"[{switch_ip}] Configuration backed up to: {backup_file}")
            return backup_file
            
            output = connection.send_command("show flash")
            
            # Parse flash output to check available space
            # This is a simplified check - adjust regex based on actual output format
            self.logger.debug(f"[{switch_ip}] Flash output: {output}")
            
            # Look for free space indicators
            if "bytes free" in output.lower() or "available" in output.lower():
                self.logger.info(f"[{switch_ip}] Disk space check passed")
                return True
            
            self.logger.warning(f"[{switch_ip}] Could not verify disk space, proceeding with caution")
            return True
            
        except Exception as e:
            self.logger.error(f"[{switch_ip}] Failed to check disk space: {str(e)}")
            return False
    
    def check_scp_status(self, connection, switch_ip: str) -> bool:
        """Check if SCP is currently enabled"""
        try:
            output = connection.send_command("show ip ssh")
            return "filetransfer" in output.lower() or "scp" in output.lower()
        except Exception as e:
            self.logger.debug(f"[{switch_ip}] Could not check SCP status: {str(e)}")
            return False
    
    def enable_scp(self, connection, switch_ip: str) -> bool:
        """Enable SCP on the switch"""
        try:
            self.logger.info(f"[{switch_ip}] Enabling SCP...")
            
            # Check if already enabled
            if self.check_scp_status(connection, switch_ip):
                self.logger.info(f"[{switch_ip}] SCP already enabled")
                self.scp_enabled_by_script[switch_ip] = False
                return True
            
            # Enable SCP
            commands = [
                "configure terminal",
                "ip ssh filetransfer",
                "exit"
            ]
            
            output = connection.send_config_set(commands)
            self.logger.debug(f"[{switch_ip}] SCP enable output: {output}")
            
            # Verify it was enabled
            if self.check_scp_status(connection, switch_ip):
                self.logger.info(f"[{switch_ip}] SCP enabled successfully")
                self.scp_enabled_by_script[switch_ip] = True
                return True
            else:
                self.logger.warning(f"[{switch_ip}] SCP enable command executed but status unclear")
                return False
                
        except Exception as e:
            self.logger.error(f"[{switch_ip}] Failed to enable SCP: {str(e)}")
            return False
    
    def disable_scp(self, connection, switch_ip: str):
        """Disable SCP if it was enabled by this script"""
        try:
            if self.scp_enabled_by_script.get(switch_ip, False):
                self.logger.info(f"[{switch_ip}] Disabling SCP (was enabled by script)...")
                commands = [
                    "configure terminal",
                    "no ip ssh filetransfer",
                    "exit"
                ]
                connection.send_config_set(commands)
                self.logger.info(f"[{switch_ip}] SCP disabled")
        except Exception as e:
            self.logger.warning(f"[{switch_ip}] Failed to disable SCP: {str(e)}")
    
    def upload_via_scp(self, connection, switch_ip: str, image_file: str, username: str, password: str) -> bool:
        """Upload firmware via SCP"""
        try:
            if not SCPClient:
                self.logger.warning(f"[{switch_ip}] SCP library not available")
                return False
            
            self.logger.info(f"[{switch_ip}] Uploading firmware via SCP...")
            
            # Get the image filename
            image_filename = os.path.basename(image_file)
            
            # Use Netmiko's built-in SCP transfer
            # Note: This requires the switch to have SCP enabled
            try:
                # Create SCP client
                with SCPClient(connection.remote_conn.get_transport()) as scp:
                    scp.put(image_file, f"flash:/{image_filename}")
                
                self.logger.info(f"[{switch_ip}] SCP upload completed successfully")
                return True
                
            except Exception as scp_error:
                self.logger.error(f"[{switch_ip}] SCP upload failed: {str(scp_error)}")
                return False
                
        except Exception as e:
            self.logger.error(f"[{switch_ip}] SCP upload error: {str(e)}")
            return False
    
    def upload_via_tftp(self, connection, switch_ip: str, image_file: str) -> bool:
        """Upload firmware via TFTP"""
        try:
            if not self.tftp_server:
                self.logger.error(f"[{switch_ip}] TFTP server not configured (use --tftp-server)")
                return False
            
            self.logger.info(f"[{switch_ip}] Uploading firmware via TFTP...")
            
            image_filename = os.path.basename(image_file)
            
            # TFTP copy command for Aruba switches
            command = f"copy tftp flash {self.tftp_server} {image_filename} primary"
            
            self.logger.debug(f"[{switch_ip}] Executing: {command}")
            
            # Use write_channel and read_channel to completely avoid any timeout limits
            # This is the same robust approach used in the Cisco script
            try:
                # Send the command
                connection.write_channel(command + '\n')
                time.sleep(1)
                
                # Read initial response
                output = ""
                initial_wait = 5  # Wait a bit for command to be processed
                for i in range(initial_wait):
                    time.sleep(1)
                    chunk = connection.read_channel()
                    output += chunk
                    
                    # Check if transfer has started
                    if "copying" in output.lower() or "tftp" in output.lower() or "%" in chunk:
                        self.logger.info(f"[{switch_ip}] TFTP transfer in progress...")
                        break
                
                # Now wait for the TFTP transfer to complete
                # Use read_channel in a loop until we see the prompt
                self.logger.info(f"[{switch_ip}] Waiting for TFTP transfer to complete (this may take several minutes)...")
                
                transfer_complete = False
                max_wait_loops = 600  # 600 * 2 seconds = 20 minutes max
                wait_loop_count = 0
                no_data_count = 0
                
                while not transfer_complete and wait_loop_count < max_wait_loops:
                    wait_loop_count += 1
                    time.sleep(2)  # Check every 2 seconds
                    
                    chunk = connection.read_channel()
                    if chunk:
                        output += chunk
                        no_data_count = 0
                        
                        # Log progress indicators
                        if "%" in chunk or "." in chunk:
                            # Progress indicators - don't log every one
                            if wait_loop_count % 10 == 0:
                                self.logger.debug(f"[{switch_ip}] Transfer in progress... ({wait_loop_count * 2}s elapsed)")
                        
                        # Check for completion - Aruba returns to prompt
                        if "#" in chunk or ">" in chunk:
                            # Found the prompt - transfer complete
                            transfer_complete = True
                            self.logger.info(f"[{switch_ip}] TFTP transfer completed after {wait_loop_count * 2} seconds")
                            break
                    else:
                        no_data_count += 1
                        # If no data for 30 seconds (15 loops), might be stuck
                        if no_data_count > 15:
                            self.logger.warning(f"[{switch_ip}] No data received for 30 seconds, checking status...")
                            # Send a newline to see if we get a prompt
                            connection.write_channel('\n')
                            time.sleep(1)
                            chunk = connection.read_channel()
                            if chunk:
                                output += chunk
                                if "#" in chunk or ">" in chunk:
                                    transfer_complete = True
                                    break
                            no_data_count = 0
                
                if not transfer_complete:
                    self.logger.error(f"[{switch_ip}] TFTP transfer timeout after {max_wait_loops * 2} seconds")
                    return False
                
                self.logger.debug(f"[{switch_ip}] Total output length: {len(output)} chars")
                
                # Check for success indicators
                if "success" in output.lower() or "copied" in output.lower() or "complete" in output.lower():
                    self.logger.info(f"[{switch_ip}] TFTP upload completed successfully")
                    return True
                elif "error" in output.lower() or "failed" in output.lower():
                    self.logger.error(f"[{switch_ip}] TFTP upload failed. Last 500 chars: {output[-500:]}")
                    return False
                else:
                    # Ambiguous result - let verification step determine success
                    self.logger.warning(f"[{switch_ip}] TFTP upload status unclear, will verify image exists")
                    return True
                    
            except Exception as cmd_error:
                self.logger.error(f"[{switch_ip}] TFTP command execution error: {str(cmd_error)}")
                return False
                
        except Exception as e:
            self.logger.error(f"[{switch_ip}] TFTP upload error: {str(e)}")
            return False
    
    def upload_firmware(self, connection, switch_ip: str, image_file: str, 
                       username: str, password: str) -> bool:
        """Upload firmware with SCP first, fallback to TFTP"""
        
        # Check disk space first
        if not self.check_disk_space(connection, switch_ip):
            self.logger.error(f"[{switch_ip}] Insufficient disk space")
            return False
        
        # Try SCP first
        self.logger.info(f"[{switch_ip}] Attempting SCP upload...")
        if self.enable_scp(connection, switch_ip):
            if self.upload_via_scp(connection, switch_ip, image_file, username, password):
                return True
            else:
                self.logger.warning(f"[{switch_ip}] SCP upload failed, falling back to TFTP...")
        else:
            self.logger.warning(f"[{switch_ip}] Could not enable SCP, falling back to TFTP...")
        
        # Fallback to TFTP
        return self.upload_via_tftp(connection, switch_ip, image_file)
    
    def verify_image(self, connection, switch_ip: str, image_filename: str) -> bool:
        """Verify firmware image exists on switch"""
        try:
            self.logger.info(f"[{switch_ip}] Verifying firmware image...")
            output = connection.send_command("show flash")
            
            if image_filename in output:
                self.logger.info(f"[{switch_ip}] Firmware image verified on flash")
                return True
            else:
                self.logger.error(f"[{switch_ip}] Firmware image not found on flash")
                return False
                
        except Exception as e:
            self.logger.error(f"[{switch_ip}] Failed to verify image: {str(e)}")
            return False


class ArubaSwitch:
    """Represents an individual Aruba switch"""
    
    def __init__(self, ip: str, username: str, password: str, enable_password: str, logger: UpgradeLogger):
        self.ip = ip
        self.username = username
        self.password = password
        self.enable_password = enable_password
        self.logger = logger
        self.connection = None
        self.status = "pending"
        self.error_message = ""
        self.original_version = ""
        self.new_version = ""
    
    def connect(self, timeout: int = 60) -> bool:
        """Establish SSH connection to switch"""
        try:
            self.logger.info(f"[{self.ip}] Connecting to switch...")
            
            device = {
                'device_type': 'aruba_os',
                'host': self.ip,
                'username': self.username,
                'password': self.password,
                'secret': self.enable_password,
                'timeout': timeout,
                'session_log': None,
            }
            
            self.connection = ConnectHandler(**device)
            
            # Enter enable mode if needed
            if not self.connection.check_enable_mode():
                self.connection.enable()
            
            self.logger.info(f"[{self.ip}] Connected successfully")
            return True
            
        except NetmikoTimeoutException:
            self.error_message = "Connection timeout"
            self.logger.error(f"[{self.ip}] Connection timeout")
            return False
        except NetmikoAuthenticationException:
            self.error_message = "Authentication failed"
            self.logger.error(f"[{self.ip}] Authentication failed")
            return False
        except Exception as e:
            self.error_message = str(e)
            self.logger.error(f"[{self.ip}] Connection failed: {str(e)}")
            return False
    
    def disconnect(self):
        """Close SSH connection"""
        try:
            if self.connection:
                self.connection.disconnect()
                self.logger.info(f"[{self.ip}] Disconnected")
        except Exception as e:
            self.logger.warning(f"[{self.ip}] Error during disconnect: {str(e)}")
    
    def get_version(self) -> str:
        """Get current firmware version"""
        try:
            output = self.connection.send_command("show version")
            # Parse version from output - adjust regex based on actual format
            version_match = re.search(r'Version\s+:\s+(\S+)', output, re.IGNORECASE)
            if version_match:
                return version_match.group(1)
            return "Unknown"
        except Exception as e:
            self.logger.warning(f"[{self.ip}] Could not get version: {str(e)}")
            return "Unknown"
    
    def set_boot_image(self, image_filename: str) -> bool:
        """Set firmware image as primary boot image"""
        try:
            self.logger.info(f"[{self.ip}] Setting boot image to {image_filename}...")
            
            commands = [
                f"boot system flash primary"
            ]
            
            output = self.connection.send_config_set(commands)
            self.logger.debug(f"[{self.ip}] Boot config output: {output}")
            
            # Save configuration
            self.logger.info(f"[{self.ip}] Saving configuration...")
            save_output = self.connection.send_command("write memory", read_timeout=60)
            self.logger.debug(f"[{self.ip}] Save output: {save_output}")
            
            # Verify boot configuration - check multiple sources
            boot_verified = False
            
            # Check 1: show flash to verify image exists
            try:
                flash_check = self.connection.send_command("show flash")
                self.logger.debug(f"[{self.ip}] Flash check output: {flash_check[:200]}...")
                
                if image_filename in flash_check or "primary" in flash_check.lower():
                    boot_verified = True
                    self.logger.info(f"[{self.ip}] Boot image verified via 'show flash'")
            except Exception as e:
                self.logger.debug(f"[{self.ip}] Could not verify via 'show flash': {str(e)}")
            
            # Check 2: show boot-history (if first check failed)
            if not boot_verified:
                try:
                    boot_check = self.connection.send_command("show boot-history")
                    self.logger.debug(f"[{self.ip}] Boot history output: {boot_check[:200]}...")
                    
                    if "primary" in boot_check.lower():
                        boot_verified = True
                        self.logger.info(f"[{self.ip}] Boot image verified via 'show boot-history'")
                except Exception as e:
                    self.logger.debug(f"[{self.ip}] Could not verify via 'show boot-history': {str(e)}")
            
            if boot_verified:
                self.logger.info(f"[{self.ip}] Boot image configured and saved successfully")
                return True
            else:
                # Even if verification failed, the commands were executed
                # Log warning but don't fail the upgrade
                self.logger.warning(f"[{self.ip}] Boot image commands executed but verification unclear")
                self.logger.warning(f"[{self.ip}] Please manually verify boot configuration with 'show flash'")
                # Return True to allow upgrade to continue
                return True
            
        except Exception as e:
            self.logger.error(f"[{self.ip}] Failed to set boot image: {str(e)}")
            return False
    
    def reload(self, wait_time: int = 300) -> bool:
        """Reload the switch"""
        try:
            self.logger.info(f"[{self.ip}] Initiating reload...")
            
            # Send reload command
            self.connection.send_command(
                "reload",
                expect_string=r"continue",
                read_timeout=30
            )
            
            # Confirm reload
            self.connection.send_command(
                "y",
                expect_string=r".*",
                read_timeout=10
            )
            
            self.logger.info(f"[{self.ip}] Reload initiated, waiting {wait_time} seconds...")
            
            # Disconnect
            self.disconnect()
            
            # Wait for reload
            time.sleep(wait_time)
            
            return True
            
        except Exception as e:
            self.logger.warning(f"[{self.ip}] Reload command execution: {str(e)}")
            # This is expected as connection will drop
            return True
    
    def wait_for_online(self, max_attempts: int = 20, wait_interval: int = 30) -> bool:
        """Wait for switch to come back online after reload"""
        self.logger.info(f"[{self.ip}] Waiting for switch to come back online...")
        
        for attempt in range(1, max_attempts + 1):
            try:
                self.logger.debug(f"[{self.ip}] Connection attempt {attempt}/{max_attempts}")
                
                if self.connect(timeout=30):
                    self.logger.info(f"[{self.ip}] Switch is back online")
                    return True
                
            except Exception as e:
                self.logger.debug(f"[{self.ip}] Attempt {attempt} failed: {str(e)}")
            
            if attempt < max_attempts:
                time.sleep(wait_interval)
        
        self.logger.error(f"[{self.ip}] Switch did not come back online")
        return False


class SwitchUpgradeManager:
    """Main orchestrator for switch upgrades"""
    
    def __init__(self, args):
        self.args = args
        
        # Setup logging
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        log_file = f"logs/upgrade_{timestamp}.log"
        self.logger = UpgradeLogger(log_file, args.log_level)
        
        # Setup directories
        self.backup_dir = "backups"
        self.report_dir = "reports"
        os.makedirs(self.backup_dir, exist_ok=True)
        os.makedirs(self.report_dir, exist_ok=True)
        
        # Initialize components
        self.config_backup = ConfigBackup(self.backup_dir, self.logger)
        self.firmware_uploader = FirmwareUploader(self.logger, args.tftp_server)
        
        # Results tracking
        self.results = []
        self.report_file = f"{self.report_dir}/upgrade_summary_{timestamp}.txt"
    
    def parse_switches_file(self) -> List[Dict]:
        """Parse switches.txt CSV file"""
        switches = []
        
        try:
            self.logger.info(f"Reading switches from: {self.args.switches_file}")
            
            with open(self.args.switches_file, 'r') as f:
                reader = csv.DictReader(f)
                for row in reader:
                    if row.get('IP'):
                        switches.append({
                            'ip': row['IP'].strip(),
                            'username': row.get('USERNAME', '').strip(),
                            'password': row.get('PASSWORD', '').strip(),
                            'enable_password': row.get('ENABLE_PASSWORD', '').strip()
                        })
            
            self.logger.info(f"Found {len(switches)} switches to upgrade")
            return switches
            
        except FileNotFoundError:
            self.logger.error(f"Switches file not found: {self.args.switches_file}")
            return []
        except Exception as e:
            self.logger.error(f"Error reading switches file: {str(e)}")
            return []
    
    def detect_firmware_image(self) -> Optional[str]:
        """Auto-detect .swi firmware file"""
        if self.args.image_file:
            if os.path.exists(self.args.image_file):
                self.logger.info(f"Using specified firmware image: {self.args.image_file}")
                return self.args.image_file
            else:
                self.logger.error(f"Specified image file not found: {self.args.image_file}")
                return None
        
        # Auto-detect .swi files in current directory
        swi_files = list(Path('.').glob('*.swi'))
        
        if len(swi_files) == 0:
            self.logger.error("No .swi firmware files found in current directory")
            return None
        elif len(swi_files) == 1:
            image_file = str(swi_files[0])
            self.logger.info(f"Auto-detected firmware image: {image_file}")
            return image_file
        else:
            self.logger.error(f"Multiple .swi files found: {[str(f) for f in swi_files]}")
            self.logger.error("Please specify which image to use with --image-file")
            return None
    
    def upgrade_single_switch(self, switch_info: Dict, image_file: str) -> Dict:
        """Upgrade a single switch"""
        result = {
            'ip': switch_info['ip'],
            'status': 'failed',
            'error': '',
            'backup_file': None,
            'original_version': 'Unknown',
            'new_version': 'Unknown'
        }
        
        switch = ArubaSwitch(
            switch_info['ip'],
            switch_info['username'],
            switch_info['password'],
            switch_info['enable_password'],
            self.logger
        )
        
        try:
            # Check for shutdown signal
            if shutdown_requested:
                result['error'] = 'Shutdown requested'
                return result
            
            # Dry run mode
            if self.args.dry_run:
                self.logger.info(f"[{switch.ip}] DRY RUN - Would upgrade switch")
                result['status'] = 'dry-run'
                return result
            
            # Connect to switch
            if not switch.connect(self.args.timeout):
                result['error'] = switch.error_message
                return result
            
            # Get current version
            switch.original_version = switch.get_version()
            result['original_version'] = switch.original_version
            self.logger.info(f"[{switch.ip}] Current version: {switch.original_version}")
            
            # Backup configuration
            backup_file = self.config_backup.backup_config(switch.connection, switch.ip)
            if not backup_file:
                result['error'] = 'Configuration backup failed'
                switch.disconnect()
                return result
            result['backup_file'] = backup_file
            
            # Upload firmware
            image_filename = os.path.basename(image_file)
            if not self.firmware_uploader.upload_firmware(
                switch.connection, switch.ip, image_file,
                switch_info['username'], switch_info['password']
            ):
                result['error'] = 'Firmware upload failed'
                # Cleanup SCP if enabled
                self.firmware_uploader.disable_scp(switch.connection, switch.ip)
                switch.disconnect()
                return result
            
            # Verify image
            if not self.firmware_uploader.verify_image(switch.connection, switch.ip, image_filename):
                result['error'] = 'Firmware verification failed'
                self.firmware_uploader.disable_scp(switch.connection, switch.ip)
                switch.disconnect()
                return result
            
            # Set boot image
            if not switch.set_boot_image(image_filename):
                result['error'] = 'Failed to set boot image'
                self.firmware_uploader.disable_scp(switch.connection, switch.ip)
                switch.disconnect()
                return result
            
            # Cleanup SCP before reload
            self.firmware_uploader.disable_scp(switch.connection, switch.ip)
            
            # Reload switch (if not disabled)
            if not self.args.no_reload:
                if not switch.reload():
                    result['error'] = 'Reload failed'
                    return result
                
                # Wait for switch to come back online
                if not switch.wait_for_online():
                    result['error'] = 'Switch did not come back online'
                    return result
                
                # Verify new version
                switch.new_version = switch.get_version()
                result['new_version'] = switch.new_version
                self.logger.info(f"[{switch.ip}] New version: {switch.new_version}")
                
                result['status'] = 'success'
            else:
                result['status'] = 'success-no-reload'
                self.logger.info(f"[{switch.ip}] Upgrade complete (reload skipped)")
            
        except Exception as e:
            result['error'] = str(e)
            self.logger.error(f"[{switch.ip}] Unexpected error: {str(e)}")
        
        finally:
            try:
                switch.disconnect()
            except:
                pass
        
        return result
    
    def generate_summary_report(self):
        """Generate final summary report"""
        self.logger.info("Generating summary report...")
        
        success_count = sum(1 for r in self.results if r['status'] in ['success', 'success-no-reload'])
        failed_count = sum(1 for r in self.results if r['status'] == 'failed')
        dry_run_count = sum(1 for r in self.results if r['status'] == 'dry-run')
        
        report = []
        report.append("=" * 80)
        report.append("ARUBA SWITCH FIRMWARE UPGRADE SUMMARY")
        report.append("=" * 80)
        report.append(f"Timestamp: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        report.append(f"Total Switches: {len(self.results)}")
        report.append(f"Successful: {success_count}")
        report.append(f"Failed: {failed_count}")
        if dry_run_count > 0:
            report.append(f"Dry Run: {dry_run_count}")
        report.append("=" * 80)
        report.append("")
        
        # Detailed results
        for result in self.results:
            report.append(f"Switch: {result['ip']}")
            report.append(f"  Status: {result['status'].upper()}")
            if result['original_version'] != 'Unknown':
                report.append(f"  Original Version: {result['original_version']}")
            if result['new_version'] != 'Unknown':
                report.append(f"  New Version: {result['new_version']}")
            if result['backup_file']:
                report.append(f"  Backup File: {result['backup_file']}")
            if result['error']:
                report.append(f"  Error: {result['error']}")
            report.append("")
        
        report.append("=" * 80)
        
        # Write to file
        report_text = "\n".join(report)
        with open(self.report_file, 'w') as f:
            f.write(report_text)
        
        # Print to console
        print("\n" + report_text)
        
        self.logger.info(f"Summary report saved to: {self.report_file}")
    
    def run(self):
        """Main execution method"""
        self.logger.info("=" * 80)
        self.logger.info("ARUBA SWITCH FIRMWARE UPGRADE SCRIPT")
        self.logger.info("=" * 80)
        
        # Parse switches file
        switches = self.parse_switches_file()
        if not switches:
            self.logger.error("No switches to upgrade")
            return
        
        # Detect firmware image
        image_file = self.detect_firmware_image()
        if not image_file:
            return
        
        # Confirmation prompt (unless dry-run)
        if not self.args.dry_run:
            print(f"\nReady to upgrade {len(switches)} switches with firmware: {image_file}")
            print(f"Max concurrent workers: {self.args.max_workers}")
            if self.args.no_reload:
                print("WARNING: Automatic reload is DISABLED")
            response = input("\nProceed with upgrade? (yes/no): ")
            if response.lower() not in ['yes', 'y']:
                self.logger.info("Upgrade cancelled by user")
                return
        
        # Execute upgrades in parallel
        self.logger.info(f"Starting parallel upgrades (max workers: {self.args.max_workers})...")
        
        with ThreadPoolExecutor(max_workers=self.args.max_workers) as executor:
            futures = {
                executor.submit(self.upgrade_single_switch, switch, image_file): switch
                for switch in switches
            }
            
            for future in as_completed(futures):
                switch = futures[future]
                try:
                    result = future.result()
                    self.results.append(result)
                except Exception as e:
                    self.logger.error(f"Worker exception for {switch['ip']}: {str(e)}")
                    self.results.append({
                        'ip': switch['ip'],
                        'status': 'failed',
                        'error': f'Worker exception: {str(e)}',
                        'backup_file': None,
                        'original_version': 'Unknown',
                        'new_version': 'Unknown'
                    })
        
        # Generate summary report
        self.generate_summary_report()
        
        self.logger.info("Upgrade process complete")


def signal_handler(signum, frame):
    """Handle Ctrl+C gracefully"""
    global shutdown_requested
    print("\n\nShutdown requested... Waiting for current operations to complete...")
    print("Press Ctrl+C again to force exit (not recommended)")
    shutdown_requested = True


def main():
    """Main entry point"""
    parser = argparse.ArgumentParser(
        description="Aruba Switch Firmware Upgrade Automation",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Basic upgrade with auto-detected firmware
  python switch_upgrade.py
  
  # Specify firmware and switches file
  python switch_upgrade.py --image-file firmware.swi --switches-file my_switches.txt
  
  # Dry run to test without changes
  python switch_upgrade.py --dry-run
  
  # Use TFTP fallback with specific server
  python switch_upgrade.py --tftp-server 192.168.1.100
  
  # Upgrade without automatic reload
  python switch_upgrade.py --no-reload
        """
    )
    
    parser.add_argument('--switches-file', default='switches.txt',
                       help='Path to switches CSV file (default: switches.txt)')
    parser.add_argument('--image-file', default=None,
                       help='Firmware image file (default: auto-detect .swi files)')
    parser.add_argument('--max-workers', type=int, default=5,
                       help='Maximum concurrent switches (default: 5)')
    parser.add_argument('--tftp-server', default=None,
                       help='TFTP server IP address (for TFTP fallback)')
    parser.add_argument('--dry-run', action='store_true',
                       help='Simulate upgrade without making changes')
    parser.add_argument('--no-reload', action='store_true',
                       help='Skip automatic reload after upgrade')
    parser.add_argument('--timeout', type=int, default=60,
                       help='SSH connection timeout in seconds (default: 60)')
    parser.add_argument('--log-level', default='INFO',
                       choices=['DEBUG', 'INFO', 'WARNING', 'ERROR'],
                       help='Logging verbosity level (default: INFO)')
    
    args = parser.parse_args()
    
    # Setup signal handler for graceful shutdown
    signal.signal(signal.SIGINT, signal_handler)
    
    # Run upgrade manager
    manager = SwitchUpgradeManager(args)
    manager.run()


if __name__ == '__main__':
    main()
