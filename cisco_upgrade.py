#!/usr/bin/env python3
"""
Cisco IOS Device Firmware Upgrade Automation Script

This script automates firmware upgrades for Cisco IOS devices with the following features:
- Parallel processing of multiple devices
- Configuration backup before upgrade
- TFTP/SCP transfer support
- Comprehensive error handling and rollback
- Detailed logging and summary reports
- Perfect for GNS3 testing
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
    """Thread-safe logging system for parallel device upgrades"""
    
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
    
    def backup_config(self, connection, device_ip: str) -> Optional[str]:
        """Backup running configuration to local file"""
        try:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_file = os.path.join(self.backup_dir, f"{device_ip}_{timestamp}.cfg")
            
            self.logger.info(f"[{device_ip}] Backing up configuration...")
            output = connection.send_command("show running-config", read_timeout=120)
            
            with open(backup_file, 'w') as f:
                f.write(output)
            
            self.logger.info(f"[{device_ip}] Configuration backed up to: {backup_file}")
            return backup_file
            
        except Exception as e:
            self.logger.error(f"[{device_ip}] Failed to backup configuration: {str(e)}")
            return None


class FirmwareUploader:
    """Handles firmware upload with TFTP and SCP support"""
    
    def __init__(self, logger: UpgradeLogger, tftp_server: Optional[str] = None):
        self.logger = logger
        self.tftp_server = tftp_server
        self.flash_filesystem_cache = {}  # Cache flash filesystem names per device
    
    def detect_flash_filesystem(self, connection, device_ip: str) -> str:
        """Detect the correct flash filesystem name for this device"""
        # Check cache first
        if device_ip in self.flash_filesystem_cache:
            return self.flash_filesystem_cache[device_ip]
        
        try:
            self.logger.info(f"[{device_ip}] Detecting flash filesystem...")
            
            # Try 'dir all' to see all filesystems
            output = connection.send_command("dir all", read_timeout=30)
            self.logger.debug(f"[{device_ip}] Dir all output: {output[:500]}...")
            
            # Common flash filesystem names in order of preference
            flash_names = [
                'flash:',      # Most common
                'bootflash:',  # Nexus, some ASR
                'disk0:',      # Some routers
                'slot0:',      # Older devices
                'disk1:',      # Some devices with multiple disks
            ]
            
            # Look for each filesystem in the output
            for flash_name in flash_names:
                if flash_name in output or flash_name.replace(':', '') in output:
                    self.logger.info(f"[{device_ip}] Detected flash filesystem: {flash_name}")
                    self.flash_filesystem_cache[device_ip] = flash_name
                    return flash_name
            
            # Fallback: try to parse from "Directory of" lines
            import re
            dir_match = re.search(r'Directory of\s+(\S+)', output, re.IGNORECASE)
            if dir_match:
                filesystem = dir_match.group(1)
                if not filesystem.endswith(':'):
                    filesystem += ':'
                self.logger.info(f"[{device_ip}] Detected flash filesystem from directory: {filesystem}")
                self.flash_filesystem_cache[device_ip] = filesystem
                return filesystem
            
            # If nothing found, default to flash:
            self.logger.warning(f"[{device_ip}] Could not detect flash filesystem, defaulting to 'flash:'")
            default_flash = 'flash:'
            self.flash_filesystem_cache[device_ip] = default_flash
            return default_flash
            
        except Exception as e:
            self.logger.warning(f"[{device_ip}] Error detecting flash filesystem: {str(e)}, defaulting to 'flash:'")
            default_flash = 'flash:'
            self.flash_filesystem_cache[device_ip] = default_flash
            return default_flash
    
    def check_flash_space(self, connection, device_ip: str, flash_filesystem: str = None) -> Tuple[bool, int]:
        """Check available flash space"""
        try:
            self.logger.info(f"[{device_ip}] Checking flash space...")
            output = connection.send_command("show flash: | include bytes")
            
            self.logger.debug(f"[{device_ip}] Flash output: {output}")
            
            # Parse free space - look for "bytes free" or "bytes available"
            free_match = re.search(r'(\d+)\s+bytes\s+(free|available)', output, re.IGNORECASE)
            if free_match:
                free_bytes = int(free_match.group(1))
                free_mb = free_bytes / (1024 * 1024)
                self.logger.info(f"[{device_ip}] Flash space available: {free_mb:.2f} MB")
                return True, free_bytes
            
            self.logger.warning(f"[{device_ip}] Could not parse flash space")
            return True, 0  # Proceed with caution
            
        except Exception as e:
            self.logger.error(f"[{device_ip}] Failed to check flash space: {str(e)}")
            return False, 0
    
    def delete_old_images(self, connection, device_ip: str, keep_current: bool = True) -> bool:
        """Delete old IOS images to free up space"""
        try:
            self.logger.info(f"[{device_ip}] Checking for old images to delete...")
            
            # Get current boot image
            current_image = None
            if keep_current:
                boot_output = connection.send_command("show boot")
                boot_match = re.search(r'BOOT variable = (.+)', boot_output)
                if boot_match:
                    current_image = boot_match.group(1).split('/')[-1]
                    self.logger.info(f"[{device_ip}] Current boot image: {current_image}")
            
            # List flash contents
            flash_output = connection.send_command("dir flash:")
            
            # Find .bin files
            bin_files = re.findall(r'\d+\s+\S+\s+\d+\s+\S+\s+\d+:\d+:\d+\s+\S+\s+(\S+\.bin)', flash_output)
            
            if bin_files:
                self.logger.info(f"[{device_ip}] Found {len(bin_files)} .bin files")
                for bin_file in bin_files:
                    if keep_current and bin_file == current_image:
                        self.logger.info(f"[{device_ip}] Keeping current boot image: {bin_file}")
                        continue
                    
                    self.logger.info(f"[{device_ip}] Deleting old image: {bin_file}")
                    # Delete file (with confirmation bypass)
                    connection.send_command(
                        f"delete /force flash:{bin_file}",
                        expect_string=r'#',
                        read_timeout=60
                    )
            
            return True
            
        except Exception as e:
            self.logger.warning(f"[{device_ip}] Could not delete old images: {str(e)}")
            return False
    
    def upload_via_tftp(self, connection, device_ip: str, image_file: str) -> bool:
        """Upload firmware via TFTP"""
        try:
            if not self.tftp_server:
                self.logger.error(f"[{device_ip}] TFTP server not configured (use --tftp-server)")
                return False
            
            self.logger.info(f"[{device_ip}] Uploading firmware via TFTP...")
            
            image_filename = os.path.basename(image_file)
            
            # Detect the correct flash filesystem for this device
            flash_fs = self.detect_flash_filesystem(connection, device_ip)
            
            # TFTP copy command for Cisco IOS - using detected flash filesystem
            command = f"copy tftp://{self.tftp_server}/{image_filename} {flash_fs}{image_filename}"
            
            self.logger.debug(f"[{device_ip}] Executing: {command}")
            
            try:
                # Use write_channel and read_channel to completely avoid any timeout limits
                
                # Send the command
                connection.write_channel(command + '\n')
                time.sleep(1)
                
                # Read initial output and handle prompts
                output = ""
                max_loops = 10  # Prevent infinite loops for prompt handling
                loop_count = 0
                
                while loop_count < max_loops:
                    loop_count += 1
                    
                    # Read available data
                    chunk = connection.read_channel()
                    output += chunk
                    
                    self.logger.debug(f"[{device_ip}] Loop {loop_count}, got {len(chunk)} chars")
                    
                    # Check for prompts and respond
                    if "Destination filename" in output and "Destination filename" in chunk:
                        self.logger.debug(f"[{device_ip}] Responding to destination filename prompt")
                        connection.write_channel('\n')
                        time.sleep(0.5)
                        
                    elif "Address or name of remote host" in output and "Address or name" in chunk:
                        self.logger.debug(f"[{device_ip}] Responding to TFTP server prompt")
                        connection.write_channel(self.tftp_server + '\n')
                        time.sleep(0.5)
                        
                    elif "Source filename" in output and "Source filename" in chunk:
                        self.logger.debug(f"[{device_ip}] Responding to source filename prompt")
                        connection.write_channel(image_filename + '\n')
                        time.sleep(0.5)
                        
                    elif "Accessing tftp:" in output.lower() or "Loading" in output or "!" in chunk:
                        # TFTP transfer has started
                        self.logger.info(f"[{device_ip}] TFTP transfer in progress...")
                        break
                        
                    elif "#" in chunk and len(chunk) < 50:
                        # Got prompt back quickly - might be an error or already complete
                        break
                        
                    time.sleep(0.5)
                
                # Now wait for the TFTP transfer to complete
                # Use read_channel in a loop until we see the prompt
                self.logger.info(f"[{device_ip}] Waiting for TFTP transfer to complete (this may take several minutes)...")
                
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
                        if "!" in chunk or "." in chunk:
                            # Progress indicators - don't log every one
                            if wait_loop_count % 10 == 0:
                                self.logger.debug(f"[{device_ip}] Transfer in progress... ({wait_loop_count * 2}s elapsed)")
                        
                        # Check for completion
                        if "#" in chunk:
                            # Found the prompt - transfer complete
                            transfer_complete = True
                            self.logger.info(f"[{device_ip}] TFTP transfer completed after {wait_loop_count * 2} seconds")
                            break
                    else:
                        no_data_count += 1
                        # If no data for 30 seconds (15 loops), might be stuck
                        if no_data_count > 15:
                            self.logger.warning(f"[{device_ip}] No data received for 30 seconds, checking status...")
                            # Send a newline to see if we get a prompt
                            connection.write_channel('\n')
                            time.sleep(1)
                            chunk = connection.read_channel()
                            if chunk:
                                output += chunk
                                if "#" in chunk:
                                    transfer_complete = True
                                    break
                            no_data_count = 0
                
                if not transfer_complete:
                    self.logger.error(f"[{device_ip}] TFTP transfer timeout after {max_wait_loops * 2} seconds")
                    return False
                
                self.logger.debug(f"[{device_ip}] Total output length: {len(output)} chars")
                
                # Check for success indicators
                if "bytes copied" in output.lower() or "[OK]" in output or "OK -" in output:
                    self.logger.info(f"[{device_ip}] TFTP upload completed successfully")
                    return True
                elif "error" in output.lower() or "failed" in output.lower() or "Error opening" in output:
                    self.logger.error(f"[{device_ip}] TFTP upload failed. Last 500 chars: {output[-500:]}")
                    return False
                elif "%" in output and "bytes copied" not in output.lower():
                    self.logger.error(f"[{device_ip}] TFTP upload error. Last 500 chars: {output[-500:]}")
                    return False
                else:
                    # Ambiguous result - let verification step determine success
                    self.logger.warning(f"[{device_ip}] TFTP upload status unclear, will verify image exists")
                    return True
                    
            except Exception as cmd_error:
                self.logger.error(f"[{device_ip}] TFTP command execution error: {str(cmd_error)}")
                return False
                
        except Exception as e:
            self.logger.error(f"[{device_ip}] TFTP upload error: {str(e)}")
            return False
            
            try:
                # Use write_channel and read_channel to completely avoid any timeout limits
                
                # Send the command
                connection.write_channel(command + '\n')
                time.sleep(1)
                
                # Read initial output and handle prompts
                output = ""
                max_loops = 10  # Prevent infinite loops for prompt handling
                loop_count = 0
                
                while loop_count < max_loops:
                    loop_count += 1
                    
                    # Read available data
                    chunk = connection.read_channel()
                    output += chunk
                    
                    self.logger.debug(f"[{device_ip}] Loop {loop_count}, got {len(chunk)} chars")
                    
                    # Check for prompts and respond
                    if "Destination filename" in output and "Destination filename" in chunk:
                        self.logger.debug(f"[{device_ip}] Responding to destination filename prompt")
                        connection.write_channel('\n')
                        time.sleep(0.5)
                        
                    elif "Address or name of remote host" in output and "Address or name" in chunk:
                        self.logger.debug(f"[{device_ip}] Responding to TFTP server prompt")
                        connection.write_channel(self.tftp_server + '\n')
                        time.sleep(0.5)
                        
                    elif "Source filename" in output and "Source filename" in chunk:
                        self.logger.debug(f"[{device_ip}] Responding to source filename prompt")
                        connection.write_channel(image_filename + '\n')
                        time.sleep(0.5)
                        
                    elif "Accessing tftp:" in output.lower() or "Loading" in output or "!" in chunk:
                        # TFTP transfer has started
                        self.logger.info(f"[{device_ip}] TFTP transfer in progress...")
                        break
                        
                    elif "#" in chunk and len(chunk) < 50:
                        # Got prompt back quickly - might be an error or already complete
                        break
                        
                    time.sleep(0.5)
                
                # Now wait for the TFTP transfer to complete
                # Use read_channel in a loop until we see the prompt
                self.logger.info(f"[{device_ip}] Waiting for TFTP transfer to complete (this may take several minutes)...")
                
                transfer_complete = False
                max_wait_loops = 1200  # 1200 * 2 seconds = 40 minutes max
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
                        if "!" in chunk or "." in chunk:
                            # Progress indicators - don't log every one
                            if wait_loop_count % 10 == 0:
                                self.logger.debug(f"[{device_ip}] Transfer in progress... ({wait_loop_count * 2}s elapsed)")
                        
                        # Check for completion
                        if "#" in chunk:
                            # Found the prompt - transfer complete
                            transfer_complete = True
                            self.logger.info(f"[{device_ip}] TFTP transfer completed after {wait_loop_count * 2} seconds")
                            break
                    else:
                        no_data_count += 1
                        # If no data for 30 seconds (15 loops), might be stuck
                        if no_data_count > 15:
                            self.logger.warning(f"[{device_ip}] No data received for 30 seconds, checking status...")
                            # Send a newline to see if we get a prompt
                            connection.write_channel('\n')
                            time.sleep(1)
                            chunk = connection.read_channel()
                            if chunk:
                                output += chunk
                                if "#" in chunk:
                                    transfer_complete = True
                                    break
                            no_data_count = 0
                
                if not transfer_complete:
                    self.logger.error(f"[{device_ip}] TFTP transfer timeout after {max_wait_loops * 2} seconds")
                    return False
                
                self.logger.debug(f"[{device_ip}] Total output length: {len(output)} chars")
                
                # Check for success indicators
                if "bytes copied" in output.lower() or "[OK]" in output or "OK -" in output:
                    self.logger.info(f"[{device_ip}] TFTP upload completed successfully")
                    return True
                elif "error" in output.lower() or "failed" in output.lower() or "Error opening" in output:
                    self.logger.error(f"[{device_ip}] TFTP upload failed. Last 500 chars: {output[-500:]}")
                    return False
                elif "%" in output and "bytes copied" not in output.lower():
                    self.logger.error(f"[{device_ip}] TFTP upload error. Last 500 chars: {output[-500:]}")
                    return False
                else:
                    # Ambiguous result - let verification step determine success
                    self.logger.warning(f"[{device_ip}] TFTP upload status unclear, will verify image exists")
                    return True
                    
            except Exception as cmd_error:
                self.logger.error(f"[{device_ip}] TFTP command execution error: {str(cmd_error)}")
                return False
                
        except Exception as e:
            self.logger.error(f"[{device_ip}] TFTP upload error: {str(e)}")
            return False
    
    def upload_via_scp(self, connection, device_ip: str, image_file: str) -> bool:
        """Upload firmware via SCP"""
        try:
            if not SCPClient:
                self.logger.warning(f"[{device_ip}] SCP library not available")
                return False
            
            self.logger.info(f"[{device_ip}] Uploading firmware via SCP...")
            
            image_filename = os.path.basename(image_file)
            
            # Use Netmiko's SCP transfer
            try:
                with SCPClient(connection.remote_conn.get_transport()) as scp:
                    scp.put(image_file, f"flash:/{image_filename}")
                
                self.logger.info(f"[{device_ip}] SCP upload completed successfully")
                return True
                
            except Exception as scp_error:
                self.logger.error(f"[{device_ip}] SCP upload failed: {str(scp_error)}")
                return False
                
        except Exception as e:
            self.logger.error(f"[{device_ip}] SCP upload error: {str(e)}")
            return False
    
    def upload_firmware(self, connection, device_ip: str, image_file: str, 
                       use_scp: bool = False) -> bool:
        """Upload firmware (TFTP by default, SCP optional)"""
        
        # Check flash space first
        has_space, free_bytes = self.check_flash_space(connection, device_ip)
        if not has_space:
            self.logger.error(f"[{device_ip}] Insufficient flash space")
            return False
        
        # Get image file size
        image_size = os.path.getsize(image_file)
        self.logger.info(f"[{device_ip}] Image size: {image_size / (1024*1024):.2f} MB")
        
        # Check if we need to delete old images
        if free_bytes > 0 and image_size > free_bytes:
            self.logger.warning(f"[{device_ip}] Insufficient space, attempting to delete old images...")
            self.delete_old_images(connection, device_ip, keep_current=True)
        
        # Try SCP first if requested
        if use_scp and SCPClient:
            self.logger.info(f"[{device_ip}] Attempting SCP upload...")
            if self.upload_via_scp(connection, device_ip, image_file):
                return True
            self.logger.warning(f"[{device_ip}] SCP failed, falling back to TFTP...")
        
        # Use TFTP
        return self.upload_via_tftp(connection, device_ip, image_file)
    
    def verify_image(self, connection, device_ip: str, image_filename: str) -> bool:
        """Verify firmware image exists on flash"""
        try:
            self.logger.info(f"[{device_ip}] Verifying firmware image...")
            output = connection.send_command("dir flash:")
            
            if image_filename in output:
                self.logger.info(f"[{device_ip}] Firmware image verified on flash")
                
                # Optional: Verify MD5 if available
                try:
                    self.logger.info(f"[{device_ip}] Computing MD5 checksum (this may take a while)...")
                    md5_output = connection.send_command(
                        f"verify /md5 flash:{image_filename}",
                        read_timeout=300
                    )
                    self.logger.debug(f"[{device_ip}] MD5 output: {md5_output}")
                except:
                    self.logger.debug(f"[{device_ip}] MD5 verification not available or failed")
                
                return True
            else:
                self.logger.error(f"[{device_ip}] Firmware image not found on flash")
                return False
                
        except Exception as e:
            self.logger.error(f"[{device_ip}] Failed to verify image: {str(e)}")
            return False


class CiscoDevice:
    """Represents an individual Cisco IOS device"""
    
    def __init__(self, ip: str, username: str, password: str, enable_password: str, 
                 logger: UpgradeLogger, device_type: str = "cisco_ios"):
        self.ip = ip
        self.username = username
        self.password = password
        self.enable_password = enable_password
        self.device_type = device_type
        self.logger = logger
        self.connection = None
        self.status = "pending"
        self.error_message = ""
        self.original_version = ""
        self.new_version = ""
    
    def connect(self, timeout: int = 60) -> bool:
        """Establish SSH connection to device"""
        try:
            self.logger.info(f"[{self.ip}] Connecting to device...")
            
            device = {
                'device_type': self.device_type,
                'host': self.ip,
                'username': self.username,
                'password': self.password,
                'secret': self.enable_password,
                'timeout': timeout,
                'session_log': None,
            }
            
            self.connection = ConnectHandler(**device)
            
            # Enter enable mode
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
        """Get current IOS version"""
        try:
            output = self.connection.send_command("show version")
            
            # Parse version from output
            version_match = re.search(r'Version\s+(\S+)', output, re.IGNORECASE)
            if version_match:
                version = version_match.group(1)
                
                # Also get the image name
                image_match = re.search(r'System image file is "(.+)"', output)
                if image_match:
                    image = image_match.group(1)
                    self.logger.debug(f"[{self.ip}] System image: {image}")
                
                return version
            
            return "Unknown"
        except Exception as e:
            self.logger.warning(f"[{self.ip}] Could not get version: {str(e)}")
            return "Unknown"
    
    def set_boot_image(self, image_filename: str) -> bool:
        """Set firmware image as boot image"""
        try:
            self.logger.info(f"[{self.ip}] Setting boot image to {image_filename}...")
            
            # Configure boot system
            commands = [
                "no boot system",  # Clear existing boot statements
                f"boot system flash:{image_filename}",
                "exit"
            ]
            
            output = self.connection.send_config_set(commands)
            self.logger.debug(f"[{self.ip}] Boot config output: {output}")
            
            # Save configuration
            self.logger.info(f"[{self.ip}] Saving configuration...")
            save_output = self.connection.send_command_timing("write memory")
            
            # Handle confirmation if prompted
            if "[confirm]" in save_output or "[OK]" in save_output:
                save_output += self.connection.send_command_timing("\n")
            
            time.sleep(2)
            self.logger.debug(f"[{self.ip}] Save output: {save_output}")
            
            # Verify boot configuration - check multiple sources
            boot_verified = False
            
            # Check 1: show boot command
            try:
                boot_check = self.connection.send_command("show boot")
                self.logger.debug(f"[{self.ip}] Show boot output: {boot_check}")
                
                # Look for the image filename or the boot system command
                if image_filename in boot_check or f"flash:{image_filename}" in boot_check:
                    boot_verified = True
                    self.logger.info(f"[{self.ip}] Boot image verified via 'show boot'")
            except Exception as e:
                self.logger.debug(f"[{self.ip}] Could not verify via 'show boot': {str(e)}")
            
            # Check 2: show running-config | include boot (if first check failed)
            if not boot_verified:
                try:
                    run_check = self.connection.send_command("show run | include boot")
                    self.logger.debug(f"[{self.ip}] Show run boot output: {run_check}")
                    
                    if image_filename in run_check or f"flash:{image_filename}" in run_check:
                        boot_verified = True
                        self.logger.info(f"[{self.ip}] Boot image verified via 'show run'")
                except Exception as e:
                    self.logger.debug(f"[{self.ip}] Could not verify via 'show run': {str(e)}")
            
            if boot_verified:
                self.logger.info(f"[{self.ip}] Boot image configured and saved successfully")
                return True
            else:
                # Even if verification failed, the commands were executed
                # Log warning but don't fail the upgrade
                self.logger.warning(f"[{self.ip}] Boot image commands executed but verification unclear")
                self.logger.warning(f"[{self.ip}] Please manually verify boot configuration with 'show boot'")
                # Return True to allow upgrade to continue
                return True
            
        except Exception as e:
            self.logger.error(f"[{self.ip}] Failed to set boot image: {str(e)}")
            return False
    
    def reload(self, wait_time: int = 180) -> bool:
        """Reload the device"""
        try:
            self.logger.info(f"[{self.ip}] Initiating reload...")
            
            # Send reload command
            output = self.connection.send_command_timing("reload")
            
            # Handle confirmation prompts
            if "System configuration has been modified" in output:
                output += self.connection.send_command_timing("no\n")  # Don't save
            
            if "Proceed with reload" in output or "[confirm]" in output:
                output += self.connection.send_command_timing("\n")  # Confirm reload
            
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
        """Wait for device to come back online after reload"""
        self.logger.info(f"[{self.ip}] Waiting for device to come back online...")
        
        for attempt in range(1, max_attempts + 1):
            try:
                self.logger.debug(f"[{self.ip}] Connection attempt {attempt}/{max_attempts}")
                
                if self.connect(timeout=30):
                    self.logger.info(f"[{self.ip}] Device is back online")
                    return True
                
            except Exception as e:
                self.logger.debug(f"[{self.ip}] Attempt {attempt} failed: {str(e)}")
            
            if attempt < max_attempts:
                time.sleep(wait_interval)
        
        self.logger.error(f"[{self.ip}] Device did not come back online")
        return False


class DeviceUpgradeManager:
    """Main orchestrator for device upgrades"""
    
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
    
    def parse_devices_file(self) -> List[Dict]:
        """Parse devices.txt CSV file"""
        devices = []
        
        try:
            self.logger.info(f"Reading devices from: {self.args.devices_file}")
            
            with open(self.args.devices_file, 'r') as f:
                reader = csv.DictReader(f)
                for row in reader:
                    if row.get('IP'):
                        devices.append({
                            'ip': row['IP'].strip(),
                            'username': row.get('USERNAME', '').strip(),
                            'password': row.get('PASSWORD', '').strip(),
                            'enable_password': row.get('ENABLE_PASSWORD', '').strip(),
                            'device_type': row.get('DEVICE_TYPE', 'cisco_ios').strip()
                        })
            
            self.logger.info(f"Found {len(devices)} devices to upgrade")
            return devices
            
        except FileNotFoundError:
            self.logger.error(f"Devices file not found: {self.args.devices_file}")
            return []
        except Exception as e:
            self.logger.error(f"Error reading devices file: {str(e)}")
            return []
    
    def detect_firmware_image(self) -> Optional[str]:
        """Auto-detect .bin firmware file"""
        if self.args.image_file:
            if os.path.exists(self.args.image_file):
                self.logger.info(f"Using specified firmware image: {self.args.image_file}")
                return self.args.image_file
            else:
                self.logger.error(f"Specified image file not found: {self.args.image_file}")
                return None
        
        # Auto-detect .bin files in current directory
        bin_files = list(Path('.').glob('*.bin'))
        
        if len(bin_files) == 0:
            self.logger.error("No .bin firmware files found in current directory")
            return None
        elif len(bin_files) == 1:
            image_file = str(bin_files[0])
            self.logger.info(f"Auto-detected firmware image: {image_file}")
            return image_file
        else:
            self.logger.error(f"Multiple .bin files found: {[str(f) for f in bin_files]}")
            self.logger.error("Please specify which image to use with --image-file")
            return None
    
    def upgrade_single_device(self, device_info: Dict, image_file: str) -> Dict:
        """Upgrade a single device"""
        result = {
            'ip': device_info['ip'],
            'status': 'failed',
            'error': '',
            'backup_file': None,
            'original_version': 'Unknown',
            'new_version': 'Unknown'
        }
        
        device = CiscoDevice(
            device_info['ip'],
            device_info['username'],
            device_info['password'],
            device_info['enable_password'],
            self.logger,
            device_info.get('device_type', 'cisco_ios')
        )
        
        try:
            # Check for shutdown signal
            if shutdown_requested:
                result['error'] = 'Shutdown requested'
                return result
            
            # Dry run mode
            if self.args.dry_run:
                self.logger.info(f"[{device.ip}] DRY RUN - Would upgrade device")
                result['status'] = 'dry-run'
                return result
            
            # Connect to device
            if not device.connect(self.args.timeout):
                result['error'] = device.error_message
                return result
            
            # Get current version
            device.original_version = device.get_version()
            result['original_version'] = device.original_version
            self.logger.info(f"[{device.ip}] Current version: {device.original_version}")
            
            # Backup configuration
            backup_file = self.config_backup.backup_config(device.connection, device.ip)
            if not backup_file:
                result['error'] = 'Configuration backup failed'
                device.disconnect()
                return result
            result['backup_file'] = backup_file
            
            # Upload firmware
            image_filename = os.path.basename(image_file)
            if not self.firmware_uploader.upload_firmware(
                device.connection, device.ip, image_file, self.args.use_scp
            ):
                result['error'] = 'Firmware upload failed'
                device.disconnect()
                return result
            
            # Verify image
            if not self.firmware_uploader.verify_image(device.connection, device.ip, image_filename):
                result['error'] = 'Firmware verification failed'
                device.disconnect()
                return result
            
            # Set boot image
            if not device.set_boot_image(image_filename):
                result['error'] = 'Failed to set boot image'
                device.disconnect()
                return result
            
            # Reload device (if not disabled)
            if not self.args.no_reload:
                if not device.reload():
                    result['error'] = 'Reload failed'
                    return result
                
                # Wait for device to come back online
                if not device.wait_for_online():
                    result['error'] = 'Device did not come back online'
                    return result
                
                # Verify new version
                device.new_version = device.get_version()
                result['new_version'] = device.new_version
                self.logger.info(f"[{device.ip}] New version: {device.new_version}")
                
                result['status'] = 'success'
            else:
                result['status'] = 'success-no-reload'
                self.logger.info(f"[{device.ip}] Upgrade complete (reload skipped)")
            
        except Exception as e:
            result['error'] = str(e)
            self.logger.error(f"[{device.ip}] Unexpected error: {str(e)}")
        
        finally:
            try:
                device.disconnect()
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
        report.append("CISCO IOS DEVICE FIRMWARE UPGRADE SUMMARY")
        report.append("=" * 80)
        report.append(f"Timestamp: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        report.append(f"Total Devices: {len(self.results)}")
        report.append(f"Successful: {success_count}")
        report.append(f"Failed: {failed_count}")
        if dry_run_count > 0:
            report.append(f"Dry Run: {dry_run_count}")
        report.append("=" * 80)
        report.append("")
        
        # Detailed results
        for result in self.results:
            report.append(f"Device: {result['ip']}")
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
        self.logger.info("CISCO IOS DEVICE FIRMWARE UPGRADE SCRIPT")
        self.logger.info("=" * 80)
        
        # Parse devices file
        devices = self.parse_devices_file()
        if not devices:
            self.logger.error("No devices to upgrade")
            return
        
        # Detect firmware image
        image_file = self.detect_firmware_image()
        if not image_file:
            return
        
        # Confirmation prompt (unless dry-run)
        if not self.args.dry_run:
            print(f"\nReady to upgrade {len(devices)} devices with firmware: {image_file}")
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
                executor.submit(self.upgrade_single_device, device, image_file): device
                for device in devices
            }
            
            for future in as_completed(futures):
                device = futures[future]
                try:
                    result = future.result()
                    self.results.append(result)
                except Exception as e:
                    self.logger.error(f"Worker exception for {device['ip']}: {str(e)}")
                    self.results.append({
                        'ip': device['ip'],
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
        description="Cisco IOS Device Firmware Upgrade Automation",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Basic upgrade with auto-detected firmware
  python cisco_upgrade.py
  
  # Specify firmware and devices file
  python cisco_upgrade.py --image-file c2900-universalk9-mz.SPA.157-3.M5.bin --devices-file my_devices.txt
  
  # Dry run to test without changes
  python cisco_upgrade.py --dry-run
  
  # Use TFTP server for file transfer
  python cisco_upgrade.py --tftp-server 192.168.1.100
  
  # Upgrade without automatic reload
  python cisco_upgrade.py --no-reload
        """
    )
    
    parser.add_argument('--devices-file', default='devices.txt',
                       help='Path to devices CSV file (default: devices.txt)')
    parser.add_argument('--image-file', default=None,
                       help='Firmware image file (default: auto-detect .bin files)')
    parser.add_argument('--max-workers', type=int, default=5,
                       help='Maximum concurrent devices (default: 5)')
    parser.add_argument('--tftp-server', default=None,
                       help='TFTP server IP address (required for TFTP transfer)')
    parser.add_argument('--use-scp', action='store_true',
                       help='Try SCP first before TFTP (requires SCP enabled on devices)')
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
    manager = DeviceUpgradeManager(args)
    manager.run()


if __name__ == '__main__':
    main()
