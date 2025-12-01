# Aruba Switch Firmware Upgrade Automation

A robust Python script for automating firmware upgrades on Aruba switches with parallel processing, comprehensive error handling, and safety features.

## Features

- **Parallel Processing**: Upgrade multiple switches concurrently (configurable workers)
- **Smart File Transfer**: Attempts SCP first, automatically falls back to TFTP
- **Configuration Backup**: Automatically backs up running-config before upgrade
- **Safety Features**: 
  - Pre-flight validation checks
  - Disk space verification
  - Image integrity verification
  - Automatic rollback on failure
  - Dry-run mode for testing
- **Comprehensive Logging**: Thread-safe logging with detailed operation logs
- **Summary Reports**: Detailed upgrade status for each switch
- **Graceful Shutdown**: Ctrl+C handling to safely stop operations

## Requirements

- Python 3.7 or higher
- Network access to Aruba switches via SSH
- (Optional) TFTP server for fallback file transfer

## Installation

1. Clone or download this repository

2. Install required Python packages:
```bash
pip install -r requirements.txt
```

3. Ensure you have:
   - A `switches.txt` file with switch credentials (see format below)
   - A firmware image file (`.swi` format) in the same directory

## Configuration

### Switches File Format

Create a `switches.txt` file in CSV format:

```csv
IP,USERNAME,PASSWORD,ENABLE_PASSWORD
192.168.1.10,admin,mypassword,enablepassword
192.168.1.11,admin,mypassword,enablepassword
192.168.1.12,admin,mypassword,enablepassword
```

**Security Note**: This file contains plaintext passwords. Ensure appropriate file permissions:
- Windows: Right-click → Properties → Security → Restrict access
- Linux/Mac: `chmod 600 switches.txt`

### Firmware Image

Place your Aruba firmware image (`.swi` file) in the same directory as the script. The script will auto-detect it, or you can specify it with `--image-file`.

## Usage

### Basic Usage

Auto-detect firmware and upgrade all switches:
```bash
python switch_upgrade.py
```

### Common Options

Specify firmware and switches file:
```bash
python switch_upgrade.py --image-file WC_16_11_0018.swi --switches-file my_switches.txt
```

Dry run (test without making changes):
```bash
python switch_upgrade.py --dry-run
```

Use TFTP fallback with specific server:
```bash
python switch_upgrade.py --tftp-server 192.168.1.100
```

Upgrade without automatic reload:
```bash
python switch_upgrade.py --no-reload
```

Adjust concurrent workers:
```bash
python switch_upgrade.py --max-workers 10
```

Enable debug logging:
```bash
python switch_upgrade.py --log-level DEBUG
```

### All Command-Line Arguments

```
--switches-file PATH      Path to switches CSV file (default: switches.txt)
--image-file PATH         Firmware image file (default: auto-detect .swi files)
--max-workers N           Maximum concurrent switches (default: 5)
--tftp-server IP          TFTP server IP address (for TFTP fallback)
--dry-run                 Simulate upgrade without making changes
--no-reload               Skip automatic reload after upgrade
--timeout SECONDS         SSH connection timeout (default: 60)
--log-level LEVEL         Logging verbosity: DEBUG, INFO, WARNING, ERROR (default: INFO)
```

## How It Works

For each switch, the script performs the following steps:

1. **Connect**: Establish SSH connection to the switch
2. **Backup**: Save running-config to local file with timestamp
3. **Check Space**: Verify sufficient disk space on switch
4. **Enable SCP**: Attempt to enable SCP on the switch (if not already enabled)
5. **Upload Firmware**: 
   - Try SCP transfer (preferred - more secure)
   - Fall back to TFTP if SCP fails or is unavailable
6. **Verify**: Confirm firmware image exists on switch flash
7. **Configure Boot**: Set new image as primary boot image
8. **Save Config**: Write configuration to memory
9. **Cleanup**: Disable SCP if it was enabled by the script
10. **Reload**: Reload the switch (unless `--no-reload` specified)
11. **Verify**: Wait for switch to come back online and verify new version

## Output Files

The script creates the following directory structure:

```
ARUBA/
├── switch_upgrade.py
├── switches.txt
├── requirements.txt
├── logs/
│   └── upgrade_20251130_115300.log
├── backups/
│   ├── 192.168.1.10_20251130_115300.cfg
│   ├── 192.168.1.11_20251130_115305.cfg
│   └── 192.168.1.12_20251130_115310.cfg
└── reports/
    └── upgrade_summary_20251130_120000.txt
```

### Log Files

Detailed operation logs are saved to `logs/upgrade_TIMESTAMP.log` with:
- Connection attempts and status
- All commands executed
- Errors and warnings
- Timing information

### Backup Files

Configuration backups are saved to `backups/IP_TIMESTAMP.cfg` for each switch before any changes are made.

### Summary Reports

A final summary report is saved to `reports/upgrade_summary_TIMESTAMP.txt` showing:
- Overall statistics (success/failure counts)
- Per-switch status
- Original and new firmware versions
- Error messages for failed upgrades
- Backup file locations

## Troubleshooting

### Connection Timeout

If switches are timing out:
```bash
python switch_upgrade.py --timeout 120
```

### Authentication Failures

- Verify credentials in `switches.txt`
- Ensure enable password is correct
- Check that SSH is enabled on switches

### SCP Not Working

The script automatically falls back to TFTP. To use TFTP:
1. Set up a TFTP server accessible to the switches
2. Place the firmware image in the TFTP server directory
3. Run with: `python switch_upgrade.py --tftp-server YOUR_TFTP_IP`

### Insufficient Disk Space

- Manually delete old firmware images from switch flash
- Use `show flash` on the switch to check available space

### Switch Not Coming Back Online

- Check the `--timeout` setting
- Verify network connectivity
- Check switch console for boot errors
- Use backup configuration to restore if needed

## Safety and Best Practices

1. **Test First**: Always run with `--dry-run` first
2. **Start Small**: Test on 1-2 switches before upgrading all
3. **Backup**: Configuration backups are automatic, but keep additional backups
4. **Maintenance Window**: Schedule upgrades during maintenance windows
5. **TFTP Server**: Have a TFTP server ready as fallback
6. **Monitor**: Watch logs in real-time during upgrades
7. **Rollback Plan**: Keep old firmware images on switches for rollback

## Error Handling

The script includes comprehensive error handling:

- **Connection Failures**: Retries with timeout, logs error, continues with other switches
- **Authentication Errors**: Logs error, skips switch, continues with others
- **Disk Space Issues**: Checks before upload, aborts if insufficient
- **Upload Failures**: Tries SCP, falls back to TFTP, aborts if both fail
- **Verification Failures**: Aborts upgrade, keeps current firmware
- **Reload Issues**: Waits for switch to come back, flags for manual intervention if timeout

## Parallel Processing

The script uses Python's `ThreadPoolExecutor` for concurrent upgrades:

- Default: 5 concurrent switches
- Adjustable with `--max-workers`
- Thread-safe logging prevents log intermingling
- Each switch upgrade is independent

## Examples

### Example 1: Basic Upgrade
```bash
# Place firmware.swi in current directory
# Ensure switches.txt is configured
python switch_upgrade.py
```

### Example 2: Large Deployment
```bash
# Upgrade 50 switches with 10 concurrent workers
python switch_upgrade.py --max-workers 10 --tftp-server 192.168.1.100
```

### Example 3: Staged Upgrade
```bash
# Stage 1: Upload firmware but don't reload
python switch_upgrade.py --no-reload

# Stage 2: Manually reload switches during maintenance window
# (or schedule reload on switches)
```

### Example 4: Testing
```bash
# Test the entire process without making changes
python switch_upgrade.py --dry-run --log-level DEBUG
```

## Support

For issues or questions:
1. Check the log files in `logs/` directory
2. Review the summary report in `reports/` directory
3. Run with `--log-level DEBUG` for detailed troubleshooting

## License

This script is provided as-is for network automation purposes.

## Changelog

### Version 1.0
- Initial release
- SCP with TFTP fallback
- Parallel processing
- Comprehensive error handling
- Configuration backup
- Summary reporting
